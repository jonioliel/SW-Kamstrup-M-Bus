"""Exercise Kamstrup entry flows with the Home Assistant callbacks they use."""

from asyncio import run
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass, field
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType, SimpleNamespace
import sys
from uuid import uuid4

from openpyxl import Workbook
import pytest


class Required(str):
    def __new__(cls, name, *, default=None):
        marker = super().__new__(cls, name)
        marker.default = default
        marker.description = None
        return marker


class TextSelector:
    pass


class Selector:
    def __init__(self, config):
        self.config = config


@dataclass(frozen=True, kw_only=True)
class Subentry:
    data: dict
    subentry_type: str
    title: str
    unique_id: str
    subentry_id: str = field(default_factory=lambda: uuid4().hex)


@dataclass
class Entry:
    title: str = "Gateway"
    entry_id: str = "gateway"
    data: dict = field(default_factory=lambda: {
        "transport": "tcp", "host": "existing.local", "port": 4001, "scan_interval": 600,
    })
    subentries: list = field(default_factory=list)

    def get_subentries_of_type(self, subentry_type):
        return [meter for meter in self.subentries if meter.subentry_type == subentry_type]


class Flow:
    def __init_subclass__(cls, *, domain=None):
        super().__init_subclass__()

    def add_suggested_values_to_schema(self, data_schema, suggested_values):
        fields = {}
        for marker, selector in data_schema.schema.items():
            if suggested_values and marker in suggested_values:
                marker = copy(marker)
                marker.description = {"suggested_value": suggested_values[marker]}
            fields[marker] = selector
        return SimpleNamespace(schema=fields)

    def async_show_form(self, *, step_id, data_schema, errors, last_step=None,
                        description_placeholders=None):
        return SimpleNamespace(step_id=step_id, data_schema=data_schema, errors=errors,
                               description_placeholders=description_placeholders)

    def async_show_menu(self, *, step_id, menu_options):
        return SimpleNamespace(step_id=step_id, menu_options=menu_options)

    def async_abort(self, *, reason, description_placeholders=None):
        return SimpleNamespace(reason=reason, description_placeholders=description_placeholders)

    def _get_reconfigure_entry(self):
        return self.config_entry

    def async_update_and_abort(self, entry, *, title, data, unique_id):
        entry.title, entry.data = title, data
        return self.async_abort(reason="reconfigure_successful")


class ConfigEntries:
    def __init__(self, entry):
        self.entry = entry

    def async_entries(self, domain):
        return [self.entry]

    def async_add_subentry(self, entry, subentry):
        assert entry is self.entry
        assert not any(meter.unique_id == subentry.unique_id for meter in entry.subentries)
        entry.subentries.append(subentry)
        return True


@pytest.fixture
def flows(monkeypatch):
    """Load the real flow module against an isolated subset of HA's flow API."""
    def install_module(name, **attributes):
        module = ModuleType(name)
        vars(module).update(attributes)
        monkeypatch.setitem(sys.modules, name, module)

    install_module("probatio", Required=Required, Optional=Required,
                   Schema=lambda schema: SimpleNamespace(schema=schema))
    install_module("homeassistant.components.file_upload", process_uploaded_file=None)
    install_module(
        "homeassistant.config_entries",
        ConfigEntry=Entry,
        ConfigSubentry=Subentry,
        ConfigFlow=Flow,
        ConfigSubentryFlow=Flow,
        OptionsFlow=Flow,
        ConfigFlowResult=dict,
        SubentryFlowResult=dict,
    )
    install_module("homeassistant.core", HomeAssistant=object, callback=lambda fn: fn)
    install_module("homeassistant.exceptions", HomeAssistantError=RuntimeError)
    install_module(
        "homeassistant.helpers.selector",
        FileSelector=Selector,
        FileSelectorConfig=dict,
        NumberSelector=Selector,
        NumberSelectorConfig=dict,
        NumberSelectorMode=SimpleNamespace(BOX="box"),
        SelectSelector=Selector,
        SelectSelectorConfig=dict,
        SelectSelectorMode=SimpleNamespace(DROPDOWN="dropdown"),
        TextSelector=TextSelector,
    )
    flow_path = Path(__file__).resolve().parents[1] / "custom_components" / "sw_kamstrup_mbus" / "config_flow.py"
    spec = spec_from_file_location("custom_components.sw_kamstrup_mbus._test_config_flow", flow_path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def bind_flow(flow, entry):
    async def executor_job(function, *args):
        return function(*args)

    flow.config_entry = entry
    flow.hass = SimpleNamespace(
        config_entries=ConfigEntries(entry), async_add_executor_job=executor_job,
    )
    return flow


def schema_field(result, name):
    return next((key, selector) for key, selector in result.data_schema.schema.items() if key == name)


def test_manual_options_can_save_primary_address_zero_and_reject_duplicate(flows):
    entry = Entry()
    flow = bind_flow(flows.KamstrupOptionsFlow(), entry)
    menu = run(flow.async_step_init())
    assert menu.menu_options == ["manual", "upload"]
    form = run(flow.async_step_manual())
    assert form.step_id == "manual"
    assert isinstance(schema_field(form, "address")[1], TextSelector)

    result = run(flow.async_step_manual({
        "name": "Plant", "address": "0", "model": "multical_603", "mbus_id": "1234",
    }))
    assert result.reason == "meter_added"
    meter, = entry.subentries
    assert (meter.subentry_type, meter.title, meter.unique_id) == ("meter", "Plant", "0")
    assert meter.data == {
        "name": "Plant", "address": 0, "model": "multical_603", "mbus_id": "00001234",
    }

    another = bind_flow(flows.KamstrupOptionsFlow(), entry)
    duplicate = run(another.async_step_manual({
        "name": "Another", "address": "00", "model": "multical_403",
    }))
    assert duplicate.errors == {"address": "duplicate_address"}
    assert schema_field(duplicate, "name")[0].description == {"suggested_value": "Another"}
    assert entry.subentries == [meter]


def test_tcp_requires_a_port_and_preserves_saved_port_on_reconfigure(flows):
    entry = Entry()
    flow = bind_flow(flows.KamstrupConfigFlow(), entry)
    initial = run(flow.async_step_tcp())
    marker, selector = schema_field(initial, "port")
    assert isinstance(selector, TextSelector)
    assert marker.default is None
    assert marker.description is None

    invalid = run(flow.async_step_tcp({"name": "Gateway", "host": "gateway.local", "port": ""}))
    assert invalid.errors == {"port": "invalid_port"}
    form = run(flow.async_step_reconfigure())
    assert form.step_id == "reconfigure_tcp"
    assert schema_field(form, "port")[0].description == {"suggested_value": "4001"}
    result = run(flow.async_step_reconfigure_tcp({
        "name": "Changed", "host": "gateway.local", "port": "1022", "scan_interval": 600,
    }))
    assert result.reason == "reconfigure_successful"
    assert entry.data["port"] == 1022


def stub_upload(flows, monkeypatch, tmp_path, workbook):
    upload_path = tmp_path / "upload"
    workbook.save(upload_path)

    @contextmanager
    def process_uploaded_file(_hass, upload_id):
        assert upload_id == "upload"
        try:
            yield upload_path
        finally:
            upload_path.unlink()

    monkeypatch.setattr(flows, "process_uploaded_file", process_uploaded_file)
    return upload_path


def test_import_only_previews_and_saves_meters_in_the_selected_worksheet(
    flows, monkeypatch, tmp_path
):
    workbook = Workbook()
    electricity = workbook.active
    electricity.title = "חשמל"
    electricity.append(["Circuit", "Location"])
    electricity.append(["Electrical feeder", "Lobby"])
    cooling = workbook.create_sheet("מיזוג")
    cooling.append(["Name", "Address", "Model"])
    cooling.append(["Cooling plant", 12, "403"])
    other = workbook.create_sheet("אגף אחר")
    other.append(["Name", "Address", "Model"])
    other.append(["Other plant", 12, "603"])
    other.append(["Other pump", 13, "603"])
    upload_path = stub_upload(flows, monkeypatch, tmp_path, workbook)
    entry = Entry()
    flow = bind_flow(flows.KamstrupOptionsFlow(), entry)

    choice = run(flow.async_step_upload({"workbook": "upload"}))
    assert choice.step_id == "sheet"
    marker, selector = schema_field(choice, "sheet")
    assert marker.default is None
    assert marker.description is None
    assert selector.config["options"] == ["חשמל", "מיזוג", "אגף אחר"]
    assert not upload_path.exists()
    assert not entry.subentries

    invalid = run(flow.async_step_sheet({"sheet": "חשמל"}))
    assert invalid.step_id == "sheet"
    assert invalid.errors == {"sheet": "invalid_headers"}
    assert not entry.subentries

    preview = run(flow.async_step_sheet({"sheet": "מיזוג"}))
    assert preview.step_id == "preview"
    marker, selector = schema_field(preview, "meters")
    meter_option, = selector.config["options"]
    assert "Cooling plant" in meter_option["label"]
    assert "מיזוג #2" in meter_option["label"]
    assert meter_option["value"] == "מיזוג:2"
    assert not entry.subentries

    wrong_sheet = run(flow.async_step_preview({"meters": ["אגף אחר:2"]}))
    assert wrong_sheet.errors == {"meters": "invalid_selection"}
    assert not entry.subentries

    result = run(flow.async_step_preview({"meters": [meter_option["value"]]}))
    assert result.reason == "meters_imported"
    meter, = entry.subentries
    assert (meter.title, meter.data["address"], meter.data["model"]) == (
        "Cooling plant", 12, "multical_403"
    )


def test_workbook_preview_preserves_row_choices_and_rejects_duplicate_selection(
    flows, monkeypatch, tmp_path
):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "B"
    sheet.append(["Name", "Address", "Model"])
    sheet.append(["Already added", 2, "403"])
    sheet.append(["East plant", 7, "403"])
    sheet.append(["West plant", 7, "603"])
    sheet.append(["Annex", 9, "603"])
    sheet.append(["Invalid", 251, "603"])
    stub_upload(flows, monkeypatch, tmp_path, workbook)
    entry = Entry()
    saved = Subentry(data={"address": 2}, subentry_type="meter", title="Existing", unique_id="2")
    entry.subentries.append(saved)
    flow = bind_flow(flows.KamstrupOptionsFlow(), entry)

    choice = run(flow.async_step_upload({"workbook": "upload"}))
    assert choice.step_id == "sheet"
    preview = run(flow.async_step_sheet({"sheet": "B"}))
    assert preview.step_id == "preview"
    assert preview.description_placeholders["skipped"] == "1"
    assert preview.description_placeholders["invalid"] == "1"
    assert preview.description_placeholders["issues"] == "B #6 (address)"
    marker, selector = schema_field(preview, "meters")
    options = {choice["value"]: choice["label"] for choice in selector.config["options"]}
    assert set(options) == {"B:3", "B:4", "B:5"}
    assert "East plant" in options["B:3"] and "B #3" in options["B:3"]
    assert "West plant" in options["B:4"] and "B #4" in options["B:4"]
    assert marker.default == ["B:5"]
    assert entry.subentries == [saved]

    invalid = run(flow.async_step_preview({"meters": ["B:3", "B:4", "B:5"]}))
    assert invalid.errors == {"meters": "duplicate_selection"}
    assert entry.subentries == [saved]

    result = run(flow.async_step_preview({"meters": ["B:4", "B:5"]}))
    assert result.reason == "meters_imported"
    assert result.description_placeholders == {"count": "2"}
    assert [(meter.title, meter.unique_id) for meter in entry.subentries] == [
        ("Existing", "2"), ("West plant", "7"), ("Annex", "9"),
    ]
