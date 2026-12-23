"""Configure a wired M-Bus master and its Kamstrup meters."""

from __future__ import annotations

from collections import Counter
from functools import partial
from html import escape
from pathlib import Path
from types import MappingProxyType
from typing import Any

import probatio

from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentry,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    FileSelector,
    FileSelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)

from .config_model import (
    MAX_WORKBOOK_BYTES,
    ConfigurationError,
    WorkbookError,
    WorkbookImport,
    endpoint_key,
    gateway_data,
    list_meter_worksheets,
    load_meter_workbook,
    meter_data,
)
from .const import BAUD_RATES, DEFAULT_SCAN_INTERVAL, DOMAIN, MODELS, SUBENTRY_METER


def _number(minimum: int, maximum: int) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(min=minimum, max=maximum, step=1, mode=NumberSelectorMode.BOX)
    )


_INTERVAL = {probatio.Required("scan_interval", default=DEFAULT_SCAN_INTERVAL): _number(300, 3600)}
_GATEWAY_FIELDS = {probatio.Required("name"): TextSelector(), **_INTERVAL}
_GATEWAY_SCHEMAS = {
    "tcp": probatio.Schema(
        {
            **_GATEWAY_FIELDS,
            probatio.Required("host"): TextSelector(),
            probatio.Required("port"): TextSelector(),
        }
    ),
    "serial": probatio.Schema(
        {
            **_GATEWAY_FIELDS,
            probatio.Required("serial_path"): TextSelector(),
            probatio.Required("baudrate", default="2400"): SelectSelector(
                SelectSelectorConfig(options=[str(rate) for rate in BAUD_RATES])
            ),
        }
    ),
}
_METER_SCHEMA = probatio.Schema(
    {
        probatio.Required("name"): TextSelector(),
        probatio.Required("address"): TextSelector(),
        probatio.Required("model"): SelectSelector(
            SelectSelectorConfig(
                options=[{"value": key, "label": label} for key, label in MODELS.items()]
            )
        ),
        probatio.Optional("mbus_id"): TextSelector(),
    }
)
_UPLOAD_SCHEMA = probatio.Schema(
    {probatio.Required("workbook"): FileSelector(FileSelectorConfig(accept=".xlsx"))}
)


def _configured_addresses(entry: ConfigEntry, exclude: str | None = None) -> set[int]:
    return {
        meter.data["address"]
        for meter in entry.get_subentries_of_type(SUBENTRY_METER)
        if meter.subentry_id != exclude
    }


def _validate_meter(
    entry: ConfigEntry, values: dict[str, Any], exclude: str | None = None
) -> dict[str, Any]:
    meter = meter_data(values)
    if meter["address"] in _configured_addresses(entry, exclude):
        raise ConfigurationError("address", "duplicate_address")
    return meter


def _new_subentry(meter: dict[str, Any]) -> ConfigSubentry:
    return ConfigSubentry(
        data=MappingProxyType(meter),
        subentry_type=SUBENTRY_METER,
        title=meter["name"],
        unique_id=str(meter["address"]),
    )


def _read_upload(hass: HomeAssistant, file_id: str) -> tuple[bytes, list[str]]:
    # HA removes the uploaded file when the context closes. Keep the bounded
    # contents in the flow so another worksheet can be tried after a validation error.
    with process_uploaded_file(hass, file_id) as path, Path(path).open("rb") as stream:
        contents = stream.read(MAX_WORKBOOK_BYTES + 1)
    return contents, list_meter_worksheets(contents)


def _issue_details(workbook: WorkbookImport) -> dict[str, str]:
    # The details render as Markdown. Escape sheet names from the uploaded file.
    sources = []
    for issue in workbook.issues[:15]:
        sheet = escape(issue.sheet)
        for char in "\\`*_{}[]()":
            sheet = sheet.replace(char, "\\" + char)
        sources.append(f"{sheet} #{issue.row} ({issue.field or 'headers'})")
    return {
        "invalid": str(len(workbook.issues)),
        "issues": ", ".join(sources),
        "more": str(max(0, len(workbook.issues) - len(sources))),
    }


class KamstrupConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up the TCP or local serial interface."""

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_METER: KamstrupMeterFlow}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return KamstrupOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["tcp", "serial"])

    async def async_step_tcp(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._gateway_form("tcp", user_input)

    async def async_step_serial(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._gateway_form("serial", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        return await self._gateway_form(entry.data["transport"], user_input, entry)

    async def _gateway_form(
        self,
        transport: str,
        user_input: dict[str, Any] | None,
        entry: ConfigEntry | None = None,
    ) -> ConfigFlowResult:
        errors = {}
        if user_input is not None:
            try:
                title, data = gateway_data({**user_input, "transport": transport})
            except ConfigurationError as err:
                errors[err.field] = f"invalid_{err.field}"
            else:
                unique_id = endpoint_key(data)
                if entry is None:
                    await self.async_set_unique_id(unique_id)
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(title=title, data=data)
                if any(
                    other.entry_id != entry.entry_id and other.unique_id == unique_id
                    for other in self.hass.config_entries.async_entries(DOMAIN)
                ):
                    return self.async_abort(reason="already_configured")
                return self.async_update_and_abort(entry, title=title, data=data, unique_id=unique_id)

        suggested = user_input
        if suggested is None and entry is not None:
            suggested = {"name": entry.title, **entry.data}
            if transport == "serial":
                suggested["baudrate"] = str(entry.data["baudrate"])
            else:
                suggested["port"] = str(entry.data["port"])
        return self.async_show_form(
            step_id=transport if entry is None else f"reconfigure_{transport}",
            data_schema=self.add_suggested_values_to_schema(_GATEWAY_SCHEMAS[transport], suggested),
            errors=errors,
            last_step=True,
        )

    async def async_step_reconfigure_tcp(self, user_input=None) -> ConfigFlowResult:
        return await self.async_step_reconfigure(user_input)

    async def async_step_reconfigure_serial(self, user_input=None) -> ConfigFlowResult:
        return await self.async_step_reconfigure(user_input)


class KamstrupMeterFlow(ConfigSubentryFlow):
    """Add or edit one meter with a known address."""

    async def async_step_user(self, user_input=None) -> SubentryFlowResult:
        return self._meter_form("user", user_input)

    async def async_step_reconfigure(self, user_input=None) -> SubentryFlowResult:
        return self._meter_form("reconfigure", user_input, self._get_reconfigure_subentry())

    @callback
    def _meter_form(
        self, step: str, user_input: dict[str, Any] | None, existing: ConfigSubentry | None = None
    ) -> SubentryFlowResult:
        entry = self._get_entry()
        errors = {}
        if user_input is not None:
            try:
                data = _validate_meter(
                    entry, user_input, existing.subentry_id if existing is not None else None
                )
            except ConfigurationError as err:
                errors[err.field] = err.code
            else:
                if existing is None:
                    return self.async_create_entry(
                        title=data["name"], data=data, unique_id=str(data["address"])
                    )
                return self.async_update_and_abort(
                    entry, existing, title=data["name"], data=data, unique_id=str(data["address"])
                )
        suggested = user_input
        if suggested is None and existing is not None:
            suggested = {key: value for key, value in existing.data.items() if value is not None}
            suggested["address"] = str(existing.data["address"])
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(_METER_SCHEMA, suggested),
            errors=errors,
            last_step=True,
        )


class KamstrupOptionsFlow(OptionsFlow):
    """Add one meter or import a workbook to the configured gateway."""

    _upload_contents: bytes
    _worksheets: list[str]
    _workbook: WorkbookImport

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(step_id="init", menu_options=["manual", "upload"])

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors = {}
        if user_input is not None:
            entry = self.config_entry
            try:
                meter = _validate_meter(entry, user_input)
            except ConfigurationError as err:
                errors[err.field] = err.code
            else:
                self.hass.config_entries.async_add_subentry(entry, _new_subentry(meter))
                return self.async_abort(reason="meter_added")
        return self.async_show_form(
            step_id="manual",
            data_schema=self.add_suggested_values_to_schema(_METER_SCHEMA, user_input),
            errors=errors,
            last_step=True,
        )

    async def async_step_upload(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors = {}
        if user_input is not None:
            try:
                self._upload_contents, self._worksheets = await self.hass.async_add_executor_job(
                    _read_upload, self.hass, user_input["workbook"]
                )
            except WorkbookError as err:
                errors["workbook"] = str(err)
            except (HomeAssistantError, OSError, ValueError):
                errors["workbook"] = "invalid_file"
            else:
                return await self.async_step_sheet()
        return self.async_show_form(
            step_id="upload", data_schema=_UPLOAD_SCHEMA, errors=errors
        )

    async def async_step_sheet(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select exactly one worksheet before reading meter rows."""
        errors = {}
        details = ""
        if user_input is not None:
            sheet_name = user_input["sheet"]
            if sheet_name not in self._worksheets:
                errors["sheet"] = "invalid_sheet"
            else:
                try:
                    workbook = await self.hass.async_add_executor_job(
                        partial(load_meter_workbook, self._upload_contents, sheet_name=sheet_name)
                    )
                except WorkbookError as err:
                    errors["sheet"] = str(err)
                else:
                    if workbook.meters:
                        self._workbook = workbook
                        return await self.async_step_preview()
                    errors["sheet"] = "no_valid_meter_rows"
                    issue_details = _issue_details(workbook)
                    details = issue_details["issues"]
                    if issue_details["more"] != "0":
                        details += " …"
        schema = probatio.Schema(
            {
                probatio.Required("sheet"): SelectSelector(
                    SelectSelectorConfig(options=self._worksheets, mode=SelectSelectorMode.DROPDOWN)
                )
            }
        )
        return self.async_show_form(
            step_id="sheet",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
            description_placeholders={"details": details},
        )

    async def async_step_preview(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self.config_entry
        existing = _configured_addresses(entry)
        candidates = {
            f"{meter.sheet}:{meter.row}": meter
            for meter in self._workbook.meters
            if meter.data["address"] not in existing
        }
        if not candidates:
            return self.async_abort(
                reason="no_new_addresses",
                description_placeholders=_issue_details(self._workbook),
            )

        address_counts = Counter(meter.data["address"] for meter in candidates.values())
        errors = {}
        if user_input is not None:
            selected = list(dict.fromkeys(user_input.get("meters", [])))
            if not selected or any(key not in candidates for key in selected):
                errors["meters"] = "invalid_selection"
            else:
                meters = [candidates[key].data for key in selected]
                if len({meter["address"] for meter in meters}) != len(meters):
                    errors["meters"] = "duplicate_selection"
                else:
                    for meter in meters:
                        self.hass.config_entries.async_add_subentry(entry, _new_subentry(meter))
                    return self.async_abort(
                        reason="meters_imported",
                        description_placeholders={"count": str(len(meters))},
                    )
        schema = probatio.Schema(
            {
                probatio.Required(
                    "meters",
                    default=[key for key, meter in candidates.items()
                             if address_counts[meter.data["address"]] == 1],
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            {
                                "value": key,
                                "label": (
                                    f"{meter.data['address']} · {meter.data['name']} · "
                                    f"{MODELS[meter.data['model']]} · {meter.sheet} #{meter.row}"
                                ),
                            }
                            for key, meter in candidates.items()
                        ],
                        multiple=True,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="preview", data_schema=schema, errors=errors, last_step=True,
            description_placeholders={
                "skipped": str(len(self._workbook.meters) - len(candidates)),
                **_issue_details(self._workbook),
            },
        )
