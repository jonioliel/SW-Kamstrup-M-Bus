"""Configure a wired M-Bus master and its Kamstrup meters."""

from __future__ import annotations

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
    ConfigSubentryData,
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
    ConfigurationError,
    WorkbookError,
    endpoint_key,
    gateway_data,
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
        {**_GATEWAY_FIELDS, probatio.Required("host"): TextSelector(),
         probatio.Required("port"): _number(1, 65535)}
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
        probatio.Required("address"): _number(0, 250),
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


def _new_subentry(meter: dict[str, Any]) -> ConfigSubentryData:
    return ConfigSubentryData(
        data=MappingProxyType(meter),
        subentry_type=SUBENTRY_METER,
        title=meter["name"],
        unique_id=str(meter["address"]),
    )


def _read_upload(hass: HomeAssistant, file_id: str) -> list[dict[str, Any]]:
    with process_uploaded_file(hass, file_id) as path:
        return load_meter_workbook(Path(path))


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
                data = meter_data(user_input)
            except ConfigurationError as err:
                errors[err.field] = f"invalid_{err.field}"
            else:
                if data["address"] in _configured_addresses(
                    entry, existing.subentry_id if existing is not None else None
                ):
                    errors["address"] = "duplicate_address"
                elif existing is None:
                    return self.async_create_entry(
                        title=data["name"], data=data, unique_id=str(data["address"])
                    )
                else:
                    return self.async_update_and_abort(
                        entry, existing, title=data["name"], data=data, unique_id=str(data["address"])
                    )
        suggested = user_input
        if suggested is None and existing is not None:
            suggested = {key: value for key, value in existing.data.items() if value is not None}
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(_METER_SCHEMA, suggested),
            errors=errors,
            last_step=True,
        )


class KamstrupOptionsFlow(OptionsFlow):
    """Import one workbook with a confirmation before creating meters."""

    _candidates: list[dict[str, Any]]

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(step_id="init", menu_options=["upload"])

    async def async_step_upload(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors = {}
        detail = ""
        if user_input is not None:
            try:
                self._candidates = await self.hass.async_add_executor_job(
                    _read_upload, self.hass, user_input["workbook"]
                )
            except (HomeAssistantError, OSError, ValueError) as err:
                errors["workbook"] = "invalid_workbook"
                if isinstance(err, WorkbookError):
                    detail = escape(str(err))
            else:
                return await self.async_step_preview()
        return self.async_show_form(
            step_id="upload", data_schema=_UPLOAD_SCHEMA, errors=errors,
            description_placeholders={"detail": detail},
        )

    async def async_step_preview(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self.config_entry
        existing = _configured_addresses(entry)
        candidates = {
            str(meter["address"]): meter
            for meter in self._candidates if meter["address"] not in existing
        }
        if not candidates:
            return self.async_abort(reason="no_new_addresses")
        errors = {}
        if user_input is not None:
            selected = list(dict.fromkeys(user_input.get("meters", [])))
            if not selected or any(address not in candidates for address in selected):
                errors["meters"] = "invalid_selection"
            else:
                for address in selected:
                    self.hass.config_entries.async_add_subentry(
                        entry, ConfigSubentry(**_new_subentry(candidates[address]))
                    )
                return self.async_abort(reason="meters_imported", description_placeholders={"count": str(len(selected))})
        schema = probatio.Schema(
            {
                probatio.Required("meters", default=list(candidates)): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            {"value": address, "label": f"{address} · {meter['name']} · {MODELS[meter['model']]}"}
                            for address, meter in candidates.items()
                        ],
                        multiple=True,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="preview", data_schema=schema, errors=errors, last_step=True,
            description_placeholders={"skipped": str(len(self._candidates) - len(candidates))},
        )
