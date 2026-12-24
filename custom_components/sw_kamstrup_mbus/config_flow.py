"""Configure a wired M-Bus master and its Kamstrup meters."""

from __future__ import annotations

from asyncio import timeout
from collections import Counter
from collections.abc import Mapping
from functools import partial
from html import escape
from pathlib import Path
from types import MappingProxyType
from typing import Any

import probatio

from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryBaseFlow,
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
    BooleanSelector,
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
    WorkbookIssue,
    WorkbookMeter,
    endpoint_key,
    gateway_data,
    list_meter_worksheets,
    load_meter_workbook,
    meter_data,
)
from .const import (
    BAUD_RATES,
    COOLING_REGISTERS,
    DEFAULT_MULTIPLIER,
    DEFAULT_MULTIPLIER_TARGET,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    ETC_II_MAX_ADDRESS,
    ETC_II_PORT,
    ETC_II_REGISTER_FORMATS,
    ETC_II_UNIT,
    MODELS,
    MULTIPLIER_TARGETS,
    SUBENTRY_METER,
    TRANSPORT_ETC_II,
)
from .decoder import DecodeError, decode_meter
from .etc_ii import async_read_etc_ii
from .mbus import MBusConnection, MBusError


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
    TRANSPORT_ETC_II: probatio.Schema(
        {
            **_GATEWAY_FIELDS,
            probatio.Required("host"): TextSelector(),
            probatio.Required("port", default=str(ETC_II_PORT)): TextSelector(),
            probatio.Required("gateway_unit", default=ETC_II_UNIT): _number(1, 247),
            probatio.Required("cooling_register", default="unassigned"): SelectSelector(
                SelectSelectorConfig(
                    options=list(COOLING_REGISTERS), translation_key="cooling_register"
                )
            ),
            probatio.Optional("register_format", default="auto"): SelectSelector(
                SelectSelectorConfig(
                    options=list(ETC_II_REGISTER_FORMATS), translation_key="register_format"
                )
            ),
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
        probatio.Optional("multiplier"): TextSelector(),
        probatio.Optional("multiplier_target", default=DEFAULT_MULTIPLIER_TARGET): SelectSelector(
            SelectSelectorConfig(
                options=list(MULTIPLIER_TARGETS), translation_key="multiplier_target"
            )
        ),
        probatio.Optional("test_connection", default=False): BooleanSelector(),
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


def _address_supported(address: int, transport: str) -> bool:
    return transport != TRANSPORT_ETC_II or 1 <= address <= ETC_II_MAX_ADDRESS


def _validate_meter(
    values: dict[str, Any], existing_addresses: set[int], transport: str
) -> dict[str, Any]:
    meter = meter_data(values)
    if not _address_supported(meter["address"], transport):
        raise ConfigurationError("address", "invalid_etc_ii_address")
    if meter["address"] in existing_addresses:
        raise ConfigurationError("address", "duplicate_address")
    return meter


def _subentry_data(meter: dict[str, Any]) -> ConfigSubentryData:
    return ConfigSubentryData(
        data=MappingProxyType(meter),
        subentry_type=SUBENTRY_METER,
        title=meter["name"],
        unique_id=str(meter["address"]),
    )


async def _probe_meter(
    hass: HomeAssistant, gateway: Mapping[str, Any], meter: Mapping[str, Any]
) -> None:
    """Verify one addressed reading using the same transport and decoder as polling."""
    try:
        async with timeout(12):
            if gateway["transport"] == TRANSPORT_ETC_II:
                await async_read_etc_ii(
                    hass, gateway, address=meter["address"], expected_model=meter["model"],
                    expected_mbus_id=meter["mbus_id"],
                )
            else:
                connection = MBusConnection(
                    transport=gateway["transport"], host=gateway.get("host"),
                    port=gateway.get("port"), serial_path=gateway.get("serial_path"),
                    baudrate=gateway.get("baudrate", 2400),
                )
                frames = await connection.read_meter(meter["address"])
                decode_meter(
                    frames, expected_model=meter["model"], expected_mbus_id=meter["mbus_id"]
                )
    except (MBusError, TimeoutError) as err:
        raise ConfigurationError("base", "meter_connection_failed") from err
    except DecodeError as err:
        raise ConfigurationError("base", "meter_telegram_failed") from err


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



def _multiplier_label(multiplier: float, target: str) -> str:
    factor = f"×{multiplier:g}"
    return f"{factor} (Energy 2)" if target == "energy2" else factor


class _MeterSetupFlow(ConfigEntryBaseFlow):
    """Add meters during gateway creation or through its options."""

    _upload_contents: bytes
    _worksheets: list[str]
    _workbook: WorkbookImport

    def _gateway_settings(self) -> Mapping[str, Any]:
        raise NotImplementedError

    def _existing_meters(self) -> dict[int, ConfigSubentry]:
        return {}

    def _save_meters(
        self,
        meters: list[dict[str, Any]],
        *,
        reason: str,
        multiplier_updates: tuple[tuple[ConfigSubentry, float, str], ...] = (),
    ) -> ConfigFlowResult:
        raise NotImplementedError

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors = {}
        if user_input is not None:
            gateway = self._gateway_settings()
            try:
                meter = _validate_meter(user_input, set(self._existing_meters()), gateway["transport"])
                if user_input.get("test_connection"):
                    await _probe_meter(self.hass, gateway, meter)
                    if meter["address"] in self._existing_meters():
                        raise ConfigurationError("address", "duplicate_address")
            except ConfigurationError as err:
                errors[err.field] = err.code
            else:
                return self._save_meters([meter], reason="meter_added")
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
                    transport = self._gateway_settings()["transport"]
                    if transport == TRANSPORT_ETC_II:
                        eligible = []
                        issues = list(workbook.issues)
                        for row in workbook.meters:
                            if _address_supported(row.data["address"], transport):
                                eligible.append(row)
                            else:
                                issues.append(WorkbookIssue(row.sheet, row.row, "invalid_row", "address"))
                        workbook = WorkbookImport(eligible, issues)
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
        existing = self._existing_meters()
        candidates: dict[str, WorkbookMeter] = {}
        updates: dict[str, tuple[ConfigSubentry, float, str]] = {}
        options = []
        for meter in self._workbook.meters:
            address = meter.data["address"]
            model = meter.data["model"]
            multiplier = meter.data["multiplier"]
            target = meter.data["multiplier_target"]
            factor = _multiplier_label(multiplier, target)
            key = f"{meter.sheet}:{meter.row}"
            name = meter.data["name"]
            previous = existing.get(address)
            if previous is not None:
                previous_multiplier = previous.data.get("multiplier", DEFAULT_MULTIPLIER)
                previous_target = previous.data.get("multiplier_target", DEFAULT_MULTIPLIER_TARGET)
                factor_matches = multiplier == previous_multiplier and (
                    multiplier == DEFAULT_MULTIPLIER or target == previous_target
                )
                row_id = meter.data.get("mbus_id")
                if (
                    not meter.multiplier_provided
                    or factor_matches
                    or model != previous.data.get("model")
                    or (row_id and row_id != previous.data.get("mbus_id"))
                ):
                    continue
                # Invalidate an earlier selection if the existing meter or its
                # configured multiplier changes while the preview is open.
                key = f"{key}:multiplier:{previous.subentry_id}:{previous_multiplier}:{previous_target}"
                name = previous.title
                suffix = f" · {_multiplier_label(previous_multiplier, previous_target)} → {factor}"
                updates[key] = (previous, multiplier, target)
            else:
                suffix = f" · {factor}" if multiplier != DEFAULT_MULTIPLIER else ""
            candidates[key] = meter
            options.append({
                "value": key,
                "label": f"{address} · {name} · {MODELS[model]} · {meter.sheet} #{meter.row}{suffix}",
            })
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
                    return self._save_meters(
                        [candidates[key].data for key in selected if key not in updates],
                        reason="meters_imported",
                        multiplier_updates=tuple(updates[key] for key in selected if key in updates),
                    )
        schema = probatio.Schema(
            {
                probatio.Required(
                    "meters",
                    default=[
                        key for key, meter in candidates.items()
                        if key not in updates and address_counts[meter.data["address"]] == 1
                    ],
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=options,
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


class KamstrupConfigFlow(_MeterSetupFlow, ConfigFlow, domain=DOMAIN):
    """Set up the gateway and its first meters."""

    _gateway_title: str
    _gateway_data: dict[str, Any]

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
        return self.async_show_menu(
            step_id="user", menu_options=["tcp", TRANSPORT_ETC_II, "serial"]
        )

    async def async_step_tcp(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._gateway_form("tcp", user_input)

    async def async_step_etc_ii(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._gateway_form(TRANSPORT_ETC_II, user_input)

    async def async_step_serial(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._gateway_form("serial", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        if entry.data["transport"] == "serial":
            return await self._gateway_form("serial", user_input, entry)
        return self.async_show_menu(
            step_id="reconfigure", menu_options=["reconfigure_tcp", "reconfigure_etc_ii"]
        )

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
                if entry is not None and any(
                    not _address_supported(address, transport)
                    for address in _configured_addresses(entry)
                ):
                    raise ConfigurationError("base", "invalid_etc_ii_addresses")
            except ConfigurationError as err:
                errors[err.field] = err.code
            else:
                unique_id = endpoint_key(data)
                if entry is None:
                    await self.async_set_unique_id(unique_id)
                    self._abort_if_unique_id_configured()
                    self._gateway_title = title
                    self._gateway_data = data
                    return await self.async_step_add_meters()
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
            elif entry.data["transport"] == transport:
                suggested["port"] = str(entry.data["port"])
            else:
                suggested.pop("port", None)
        return self.async_show_form(
            step_id=transport if entry is None else f"reconfigure_{transport}",
            data_schema=self.add_suggested_values_to_schema(_GATEWAY_SCHEMAS[transport], suggested),
            errors=errors,
            last_step=entry is not None,
        )

    async def async_step_add_meters(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="add_meters", menu_options=["manual", "upload", "finish"]
        )

    async def async_step_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self._save_meters([])

    def _gateway_settings(self) -> Mapping[str, Any]:
        return self._gateway_data

    def _save_meters(
        self,
        meters: list[dict[str, Any]],
        *,
        reason: str = "",
        multiplier_updates: tuple[tuple[ConfigSubentry, float, str], ...] = (),
    ) -> ConfigFlowResult:
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=self._gateway_title,
            data=self._gateway_data,
            subentries=[_subentry_data(meter) for meter in meters],
        )

    async def async_step_reconfigure_tcp(self, user_input=None) -> ConfigFlowResult:
        return await self._gateway_form("tcp", user_input, self._get_reconfigure_entry())

    async def async_step_reconfigure_etc_ii(self, user_input=None) -> ConfigFlowResult:
        return await self._gateway_form(TRANSPORT_ETC_II, user_input, self._get_reconfigure_entry())

    async def async_step_reconfigure_serial(self, user_input=None) -> ConfigFlowResult:
        return await self.async_step_reconfigure(user_input)


class KamstrupMeterFlow(ConfigSubentryFlow):
    """Add or edit one meter with a known address."""

    async def async_step_user(self, user_input=None) -> SubentryFlowResult:
        return await self._meter_form("user", user_input)

    async def async_step_reconfigure(self, user_input=None) -> SubentryFlowResult:
        return await self._meter_form("reconfigure", user_input, self._get_reconfigure_subentry())

    async def _meter_form(
        self, step: str, user_input: dict[str, Any] | None, existing: ConfigSubentry | None = None
    ) -> SubentryFlowResult:
        entry = self._get_entry()
        errors = {}
        if user_input is not None:
            try:
                exclude = existing.subentry_id if existing is not None else None
                data = _validate_meter(
                    user_input, _configured_addresses(entry, exclude), entry.data["transport"]
                )
                if user_input.get("test_connection"):
                    await _probe_meter(self.hass, entry.data, data)
                    if data["address"] in _configured_addresses(entry, exclude):
                        raise ConfigurationError("address", "duplicate_address")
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
            suggested["multiplier"] = str(existing.data.get("multiplier", DEFAULT_MULTIPLIER))
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(_METER_SCHEMA, suggested),
            errors=errors,
            last_step=True,
        )


class KamstrupOptionsFlow(_MeterSetupFlow, OptionsFlow):
    """Manage meters on a configured gateway."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(step_id="init", menu_options=["manual", "upload"])

    def _gateway_settings(self) -> Mapping[str, Any]:
        return self.config_entry.data

    def _existing_meters(self) -> dict[int, ConfigSubentry]:
        return {
            meter.data["address"]: meter
            for meter in self.config_entry.get_subentries_of_type(SUBENTRY_METER)
        }

    def _save_meters(
        self,
        meters: list[dict[str, Any]],
        *,
        reason: str,
        multiplier_updates: tuple[tuple[ConfigSubentry, float, str], ...] = (),
    ) -> ConfigFlowResult:
        entry = self.config_entry
        for meter in meters:
            self.hass.config_entries.async_add_subentry(entry, ConfigSubentry(**_subentry_data(meter)))
        for meter, multiplier, target in multiplier_updates:
            self.hass.config_entries.async_update_subentry(
                entry, meter,
                data={**meter.data, "multiplier": multiplier, "multiplier_target": target},
            )
        if multiplier_updates:
            return self.async_abort(
                reason="meters_and_multipliers_saved",
                description_placeholders={"added": str(len(meters)), "updated": str(len(multiplier_updates))},
            )
        if reason == "meters_imported":
            return self.async_abort(
                reason=reason, description_placeholders={"count": str(len(meters))}
            )
        return self.async_abort(reason=reason)
