"""Exercise Kamstrup entry flows with the Home Assistant callbacks they use."""

from asyncio import run
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass, field, replace
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from typing import TypedDict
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


class BooleanSelector:
    pass


class AbortFlow(RuntimeError):
    pass


class Selector:
    def __init__(self, config):
        self.config = config


class SubentryData(TypedDict):
    data: dict
    subentry_type: str
    title: str
    unique_id: str | None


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
    unique_id: str | None = None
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
                               last_step=last_step, description_placeholders=description_placeholders)

    def async_show_menu(self, *, step_id, menu_options):
        return SimpleNamespace(step_id=step_id, menu_options=menu_options)

    def async_abort(self, *, reason, description_placeholders=None):
        return SimpleNamespace(reason=reason, description_placeholders=description_placeholders)

    async def async_set_unique_id(self, unique_id):
        self.unique_id = unique_id

    def _abort_if_unique_id_configured(self):
        if any(entry.unique_id == self.unique_id for entry in self.hass.config_entries.async_entries("")):
            raise AbortFlow("already_configured")

    def async_create_entry(self, *, title, data, subentries=None):
        self.created_entry = SimpleNamespace(title=title, data=data, subentries=tuple(subentries or ()))
        return self.created_entry

    def _get_reconfigure_entry(self):
        return self.config_entry

    def async_update_and_abort(self, entry, *, title, data, unique_id):
        entry.title, entry.data, entry.unique_id = title, data, unique_id
        return self.async_abort(reason="reconfigure_successful")


class ConfigEntries:
    def __init__(self, entry):
        self.entry = entry

    def async_entries(self, domain):
        return [] if self.entry is None else [self.entry]

    def async_add_subentry(self, entry, subentry):
        assert entry is self.entry
        assert not any(meter.unique_id == subentry.unique_id for meter in entry.subentries)
        entry.subentries.append(subentry)
        return True

    def async_update_subentry(self, entry, subentry, *, data):
        assert entry is self.entry
        index = entry.subentries.index(subentry)
        entry.subentries[index] = replace(subentry, data=data)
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
        ConfigEntryBaseFlow=Flow,
        ConfigSubentry=Subentry,
        ConfigSubentryData=SubentryData,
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
        BooleanSelector=BooleanSelector,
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


def bind_flow(flow, entry=None):
    async def executor_job(function, *args):
        return function(*args)

    flow.config_entry = entry
    flow.created_entry = None
    flow.hass = SimpleNamespace(
        config_entries=ConfigEntries(entry), async_add_executor_job=executor_job,
    )
    return flow


def schema_field(result, name):
    return next((key, selector) for key, selector in result.data_schema.schema.items() if key == name)


def test_initial_tcp_setup_saves_gateway_and_first_manual_meter_together(flows):
    flow = bind_flow(flows.KamstrupConfigFlow())
    assert run(flow.async_step_user()).menu_options == ["tcp", "etc_ii", "serial"]
    assert not run(flow.async_step_tcp()).last_step

    menu = run(flow.async_step_tcp({
        "name": "Plant gateway", "host": "Plant.Local.", "port": "1022", "scan_interval": 600,
    }))
    assert menu.step_id == "add_meters"
    assert menu.menu_options == ["manual", "upload", "finish"]
    assert flow.created_entry is None

    form = run(flow.async_step_manual())
    assert form.step_id == "manual"
    assert isinstance(schema_field(form, "address")[1], TextSelector)

    values = {
        "name": "Cooling plant", "address": "251", "model": "multical_603", "mbus_id": "1234",
    }
    invalid = run(flow.async_step_manual(values))
    assert invalid.errors == {"address": "invalid_address"}
    assert schema_field(invalid, "name")[0].description == {"suggested_value": "Cooling plant"}
    assert flow.created_entry is None

    result = run(flow.async_step_manual({**values, "address": "0"}))
    assert result is flow.created_entry
    assert flow.unique_id == "tcp:[plant.local]:1022"
    assert result.title == "Plant gateway"
    assert result.data == {
        "transport": "tcp", "host": "plant.local", "port": 1022, "scan_interval": 600,
    }
    assert result.subentries == ({
        "subentry_type": "meter",
        "title": "Cooling plant",
        "unique_id": "0",
        "data": {
            "name": "Cooling plant", "address": 0, "model": "multical_603", "mbus_id": "00001234",
            "multiplier": 1.0, "multiplier_target": "energy",
        },
    },)


def test_initial_serial_setup_can_finish_without_adding_meters(flows):
    flow = bind_flow(flows.KamstrupConfigFlow())
    assert not run(flow.async_step_serial()).last_step

    menu = run(flow.async_step_serial({
        "name": "Serial gateway", "serial_path": "/dev/ttyUSB0", "baudrate": "2400",
    }))
    assert menu.step_id == "add_meters"
    assert "finish" in menu.menu_options
    assert flow.created_entry is None

    result = run(flow.async_step_finish())
    assert result is flow.created_entry
    assert flow.unique_id == "serial:/dev/ttyUSB0"
    assert result.title == "Serial gateway"
    assert result.data == {
        "transport": "serial", "serial_path": "/dev/ttyUSB0", "baudrate": 2400, "scan_interval": 300,
    }
    assert result.subentries == ()


def test_initial_etc_ii_setup_defaults_and_enforces_meter_address_range(flows):
    flow = bind_flow(flows.KamstrupConfigFlow())
    form = run(flow.async_step_etc_ii())
    assert form.step_id == "etc_ii"
    assert schema_field(form, "port")[0].default == "502"
    assert schema_field(form, "gateway_unit")[0].default == 99
    cooling_register, selector = schema_field(form, "cooling_register")
    assert cooling_register.default == "unassigned"
    assert selector.config["options"] == ["unassigned", "energy1", "energy2"]
    register_format, selector = schema_field(form, "register_format")
    assert register_format.default == "auto"
    assert selector.config["options"] == ["auto", "fixed_point", "float32"]

    menu = run(flow.async_step_etc_ii({"name": "Cooling gateway", "host": "meters.example"}))
    assert menu.step_id == "add_meters"
    meter = {"name": "Cooling plant", "model": "multical_603"}
    for address in ("0", "241"):
        invalid = run(flow.async_step_manual({**meter, "address": address}))
        assert invalid.errors == {"address": "invalid_etc_ii_address"}
        assert flow.created_entry is None

    result = run(flow.async_step_manual({**meter, "address": "240"}))
    assert result is flow.created_entry
    saved, = result.subentries
    assert saved["data"]["address"] == 240
    assert flow.unique_id == "tcp:[meters.example]:502"
    assert result.data == {
        "transport": "etc_ii", "host": "meters.example", "port": 502,
        "gateway_unit": 99, "cooling_register": "unassigned", "scan_interval": 300,
        "register_format": "auto",
    }


def test_initial_manual_connection_check_can_retry_before_saving(flows, monkeypatch):
    flow = bind_flow(flows.KamstrupConfigFlow())
    run(flow.async_step_tcp({"name": "Plant", "host": "Plant.Local", "port": "1022"}))
    manual = run(flow.async_step_manual())
    assert isinstance(schema_field(manual, "test_connection")[1], BooleanSelector)

    attempts = []

    async def probe(hass, gateway_data, meter):
        assert hass is flow.hass
        assert flow.created_entry is None
        attempts.append((gateway_data, meter))
        if len(attempts) == 1:
            raise flows.ConfigurationError("base", "meter_connection_failed")

    monkeypatch.setattr(flows, "_probe_meter", probe)
    values = {
        "name": "Cooling plant", "address": "12", "model": "multical_603", "test_connection": True,
    }
    failed = run(flow.async_step_manual(values))
    assert failed.step_id == "manual"
    assert failed.errors == {"base": "meter_connection_failed"}
    assert schema_field(failed, "address")[0].description == {"suggested_value": "12"}
    assert flow.created_entry is None

    result = run(flow.async_step_manual(values))
    assert result is flow.created_entry
    expected_gateway = {
        "transport": "tcp", "host": "plant.local", "port": 1022, "scan_interval": 300,
    }
    expected_meter = {
        "name": "Cooling plant", "address": 12, "model": "multical_603", "mbus_id": None,
        "multiplier": 1.0, "multiplier_target": "energy",
    }
    assert attempts == [(expected_gateway, expected_meter)] * 2
    meter, = result.subentries
    assert meter["data"] == expected_meter


def test_initial_setup_rechecks_the_gateway_endpoint_before_saving(flows):
    other_gateway = Entry(unique_id="tcp:[existing.local]:4001")
    flow = bind_flow(flows.KamstrupConfigFlow(), other_gateway)
    menu = run(flow.async_step_tcp({"name": "Plant", "host": "plant.local", "port": "1022"}))
    assert menu.step_id == "add_meters"

    other_gateway.unique_id = "tcp:[plant.local]:1022"
    with pytest.raises(AbortFlow, match="already_configured"):
        run(flow.async_step_finish())
    assert flow.created_entry is None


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
        "multiplier": 1.0, "multiplier_target": "energy",
    }

    another = bind_flow(flows.KamstrupOptionsFlow(), entry)
    duplicate = run(another.async_step_manual({
        "name": "Another", "address": "00", "model": "multical_403",
    }))
    assert duplicate.errors == {"address": "duplicate_address"}
    assert schema_field(duplicate, "name")[0].description == {"suggested_value": "Another"}
    assert entry.subentries == [meter]


def test_manual_options_validates_and_saves_fractional_meter_multiplier(flows):
    entry = Entry()
    flow = bind_flow(flows.KamstrupOptionsFlow(), entry)
    form = run(flow.async_step_manual())
    assert isinstance(schema_field(form, "multiplier")[1], TextSelector)

    values = {"name": "Plant", "address": "12", "model": "multical_603"}
    invalid = run(flow.async_step_manual({**values, "multiplier": "0"}))
    assert invalid.step_id == "manual"
    assert invalid.errors == {"multiplier": "invalid_multiplier"}
    assert schema_field(invalid, "multiplier")[0].description == {"suggested_value": "0"}
    assert entry.subentries == []

    result = run(flow.async_step_manual({**values, "multiplier": "0.125"}))
    assert result.reason == "meter_added"
    meter, = entry.subentries
    assert (meter.data["multiplier"], meter.data["multiplier_target"]) == (0.125, "energy")


def test_meter_reconfigure_suggests_saved_multiplier_as_text(flows, monkeypatch):
    meter = Subentry(
        data={
            "name": "Plant", "address": 12, "model": "multical_603",
            "multiplier": 0.125, "multiplier_target": "energy2",
        },
        subentry_type="meter",
        title="Plant",
        unique_id="12",
    )
    entry = Entry(subentries=[meter])
    flow = bind_flow(flows.KamstrupMeterFlow(), entry)
    monkeypatch.setattr(flow, "_get_entry", lambda: entry, raising=False)
    monkeypatch.setattr(flow, "_get_reconfigure_subentry", lambda: meter, raising=False)

    form = run(flow.async_step_reconfigure())
    assert form.step_id == "reconfigure"
    marker, selector = schema_field(form, "multiplier")
    assert isinstance(selector, TextSelector)
    assert marker.description == {"suggested_value": "0.125"}
    assert schema_field(form, "multiplier_target")[0].description == {"suggested_value": "energy2"}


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
    menu = run(flow.async_step_reconfigure())
    assert menu.step_id == "reconfigure"
    assert menu.menu_options == ["reconfigure_tcp", "reconfigure_etc_ii"]
    form = run(flow.async_step_reconfigure_tcp())
    assert form.step_id == "reconfigure_tcp"
    assert schema_field(form, "port")[0].description == {"suggested_value": "4001"}
    result = run(flow.async_step_reconfigure_tcp({
        "name": "Changed", "host": "gateway.local", "port": "1022", "scan_interval": 600,
    }))
    assert result.reason == "reconfigure_successful"
    assert entry.data["port"] == 1022


def test_tcp_gateway_can_reconfigure_to_etc_ii_with_existing_meter(flows):
    meter = Subentry(data={"address": 12}, subentry_type="meter", title="Cooling plant", unique_id="12")
    entry = Entry(unique_id="tcp:[existing.local]:4001", subentries=[meter])
    flow = bind_flow(flows.KamstrupConfigFlow(), entry)

    menu = run(flow.async_step_reconfigure())
    assert "reconfigure_etc_ii" in menu.menu_options
    assert run(flow.async_step_reconfigure_etc_ii()).step_id == "reconfigure_etc_ii"
    result = run(flow.async_step_reconfigure_etc_ii({
        "name": "Cooling gateway", "host": "existing.local", "port": "1502", "scan_interval": 600,
        "gateway_unit": 55, "cooling_register": "energy1", "register_format": "fixed_point",
    }))

    assert result.reason == "reconfigure_successful"
    assert entry.title == "Cooling gateway"
    assert entry.unique_id == "tcp:[existing.local]:1502"
    assert entry.data == {
        "transport": "etc_ii", "host": "existing.local", "port": 1502,
        "gateway_unit": 55, "cooling_register": "energy1", "scan_interval": 600,
        "register_format": "fixed_point",
    }
    assert entry.subentries == [meter]


def test_reconfigure_to_etc_ii_rejects_incompatible_existing_meter(flows):
    meter = Subentry(data={"address": 0}, subentry_type="meter", title="Cooling plant", unique_id="0")
    entry = Entry(unique_id="tcp:[existing.local]:4001", subentries=[meter])
    original_settings = dict(entry.data)
    flow = bind_flow(flows.KamstrupConfigFlow(), entry)

    invalid = run(flow.async_step_reconfigure_etc_ii({
        "name": "Changed", "host": "existing.local", "port": "502", "scan_interval": 600,
    }))
    assert invalid.step_id == "reconfigure_etc_ii"
    assert invalid.errors == {"base": "invalid_etc_ii_addresses"}
    assert entry.title == "Gateway"
    assert entry.data == original_settings
    assert entry.unique_id == "tcp:[existing.local]:4001"
    assert entry.subentries == [meter]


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


def test_initial_workbook_setup_saves_only_the_confirmed_rows_from_the_selected_sheet(
    flows, monkeypatch, tmp_path
):
    workbook = Workbook()
    cooling = workbook.active
    cooling.title = "Cooling"
    cooling.append(["Name", "Address", "Model", "Multiplier"])
    cooling.append(["Main plant", 12, "403", 1000])
    cooling.append(["Annex", 13, "603"])
    cooling.append(["Pump", 14, "603", 0.125])
    other = workbook.create_sheet("Other Plant")
    other.append(["Name", "Address", "Model"])
    other.append(["Other plant", 12, "603"])
    upload_path = stub_upload(flows, monkeypatch, tmp_path, workbook)

    flow = bind_flow(flows.KamstrupConfigFlow())
    run(flow.async_step_tcp({"name": "Plant gateway", "host": "plant.local", "port": "1022"}))
    assert run(flow.async_step_upload()).step_id == "upload"

    choice = run(flow.async_step_upload({"workbook": "upload"}))
    assert choice.step_id == "sheet"
    assert schema_field(choice, "sheet")[1].config["options"] == ["Cooling", "Other Plant"]
    assert not upload_path.exists()
    assert flow.created_entry is None

    preview = run(flow.async_step_sheet({"sheet": "Cooling"}))
    assert preview.step_id == "preview"
    options = schema_field(preview, "meters")[1].config["options"]
    assert [option["value"] for option in options] == ["Cooling:2", "Cooling:3", "Cooling:4"]
    assert options[0]["label"].endswith(" · ×1000")
    assert "×" not in options[1]["label"]
    assert options[2]["label"].endswith(" · ×0.125")
    assert flow.created_entry is None

    wrong_sheet = run(flow.async_step_preview({"meters": ["Other Plant:2"]}))
    assert wrong_sheet.errors == {"meters": "invalid_selection"}
    assert flow.created_entry is None

    result = run(flow.async_step_preview({"meters": ["Cooling:2", "Cooling:4"]}))
    assert result is flow.created_entry
    assert result.title == "Plant gateway"
    assert result.data == {
        "transport": "tcp", "host": "plant.local", "port": 1022, "scan_interval": 300,
    }
    saved = [
        (
            meter["title"], meter["unique_id"], meter["data"]["model"],
            meter["data"]["multiplier"], meter["data"]["multiplier_target"],
        )
        for meter in result.subentries
    ]
    assert saved == [
        ("Main plant", "12", "multical_403", 1000.0, "energy"),
        ("Pump", "14", "multical_603", 0.125, "energy"),
    ]


def test_etc_ii_workbook_preview_filters_incompatible_meter_addresses(flows, monkeypatch, tmp_path):
    workbook = Workbook()
    invalid = workbook.active
    invalid.title = "Out of range"
    invalid.append(["Name", "Address", "Model"])
    invalid.append(["First invalid meter", 0, "403"])
    invalid.append(["Second invalid meter", 241, "603"])
    mixed = workbook.create_sheet("Cooling")
    mixed.append(["Name", "Address", "Model"])
    mixed.append(["Cooling plant", 1, "603"])
    mixed.append(["Invalid meter", 0, "403"])
    mixed.append(["Annex", 240, "403"])
    stub_upload(flows, monkeypatch, tmp_path, workbook)

    _, settings = flows.gateway_data({
        "name": "Gateway", "transport": "etc_ii", "host": "meters.example",
    })
    entry = Entry(data=settings)
    flow = bind_flow(flows.KamstrupOptionsFlow(), entry)
    assert run(flow.async_step_upload({"workbook": "upload"})).step_id == "sheet"

    rejected = run(flow.async_step_sheet({"sheet": "Out of range"}))
    assert rejected.step_id == "sheet"
    assert rejected.errors == {"sheet": "no_valid_meter_rows"}
    assert rejected.description_placeholders["details"] == (
        "Out of range #2 (address), Out of range #3 (address)"
    )

    preview = run(flow.async_step_sheet({"sheet": "Cooling"}))
    assert preview.step_id == "preview"
    assert preview.description_placeholders["issues"] == "Cooling #3 (address)"
    choices = schema_field(preview, "meters")[1].config["options"]
    assert [choice["value"] for choice in choices] == ["Cooling:2", "Cooling:4"]
    assert entry.subentries == []

    result = run(flow.async_step_preview({"meters": ["Cooling:2", "Cooling:4"]}))
    assert result.reason == "meters_imported"
    assert [meter.data["address"] for meter in entry.subentries] == [1, 240]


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
    assert (meter.data["multiplier"], meter.data["multiplier_target"]) == (1.0, "energy")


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


@pytest.mark.parametrize(
    ("existing_multiplier", "existing_target", "worksheet_value", "new_multiplier", "new_target", "label"),
    [
        (0.125, "energy", 1, 1.0, "energy", "×0.125 → ×1"),
        (0.125, "energy", "אנרגייה 2 פי 10", 10.0, "energy2", "×0.125 → ×10 (Energy 2)"),
        (0.125, "energy", "אנרגייה 2 ללא מכפיל", 1.0, "energy2", "×0.125 → ×1 (Energy 2)"),
        (1.0, "energy", "אנרגייה 2 ללא מכפיל", 1.0, "energy2", "×1 → ×1 (Energy 2)"),
        (1.0, "energy2", 1, 1.0, "energy", "×1 (Energy 2) → ×1"),
    ],
)
def test_workbook_import_only_updates_selected_explicit_existing_multipliers(
    flows, monkeypatch, tmp_path, existing_multiplier, existing_target,
    worksheet_value, new_multiplier, new_target, label,
):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Cooling"
    sheet.append(["Name", "Address", "Model", "Multiplier"])
    sheet.append(["Name from workbook", 12, "403", worksheet_value])
    sheet.append(["Blank multiplier", 13, "603"])
    sheet.append(["New meter", 14, "603", 2.25])
    stub_upload(flows, monkeypatch, tmp_path, workbook)

    existing = Subentry(
        data={
            "name": "Preserved name", "address": 12, "model": "multical_403",
            "mbus_id": "00001234", "multiplier": existing_multiplier,
            "multiplier_target": existing_target,
        },
        subentry_type="meter", title="Preserved name", unique_id="12",
    )
    unchanged = Subentry(
        data={"name": "Annex", "address": 13, "model": "multical_603", "multiplier": 3.0},
        subentry_type="meter", title="Annex", unique_id="13",
    )
    entry = Entry(subentries=[existing, unchanged])
    flow = bind_flow(flows.KamstrupOptionsFlow(), entry)
    assert run(flow.async_step_upload({"workbook": "upload"})).step_id == "sheet"

    preview = run(flow.async_step_sheet({"sheet": "Cooling"}))
    assert preview.step_id == "preview"
    marker, selector = schema_field(preview, "meters")
    options = {option["value"]: option["label"] for option in selector.config["options"]}
    update_key, = [key for key, option_label in options.items() if option_label.endswith(label)]
    assert set(options) == {update_key, "Cooling:4"}
    assert marker.default == ["Cooling:4"]
    assert entry.subentries == [existing, unchanged]

    result = run(flow.async_step_preview({"meters": [update_key, "Cooling:4"]}))
    assert result.reason == "meters_and_multipliers_saved"
    assert result.description_placeholders == {"added": "1", "updated": "1"}
    updated, kept, added = entry.subentries
    assert updated == replace(existing, data={
        **existing.data, "multiplier": new_multiplier, "multiplier_target": new_target,
    })
    assert kept is unchanged
    assert (added.unique_id, added.data["multiplier"], added.data["multiplier_target"]) == (
        "14", 2.25, "energy"
    )
