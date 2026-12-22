"""Validate gateway settings and import primary-address meter rosters."""

from collections.abc import Mapping
from ipaddress import ip_address
from pathlib import Path
import re
from typing import Any
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from .const import BAUD_RATES, DEFAULT_SCAN_INTERVAL, MODELS

_HEADINGS = {
    "name": "name",
    "שם": "name",
    "שם מונה": "name",
    "address": "address",
    "primary address": "address",
    "כתובת": "address",
    "model": "model",
    "דגם": "model",
    "mbus_id": "mbus_id",
    "m-bus id": "mbus_id",
}


class ConfigurationError(ValueError):
    """Identify an invalid field for the Home Assistant form."""

    def __init__(self, field: str) -> None:
        self.field = field
        super().__init__(field)


class WorkbookError(ValueError):
    """Reject a malformed workbook before changing any entries."""


def integer(value: Any, field: str, minimum: int, maximum: int) -> int:
    """Accept integral selector and Excel values without truncating."""
    if isinstance(value, bool):
        raise ConfigurationError(field)
    try:
        result = int(value)
    except (ValueError, TypeError, OverflowError) as err:
        raise ConfigurationError(field) from err
    if (isinstance(value, float) and value != result) or not minimum <= result <= maximum:
        raise ConfigurationError(field)
    return result


def gateway_data(values: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Validate the transport and its polling interval."""
    transport = values.get("transport")
    name = str(values.get("name") or "").strip()
    if not name:
        raise ConfigurationError("name")
    interval = integer(values.get("scan_interval", DEFAULT_SCAN_INTERVAL), "scan_interval", 300, 3600)
    data = {"transport": transport, "scan_interval": interval}
    if transport == "tcp":
        host = str(values.get("host") or "").strip()
        bracketed = host.startswith("[") and host.endswith("]")
        try:
            host = str(ip_address(host[1:-1] if bracketed else host))
        except ValueError:
            host = host.rstrip(".").lower()
            if len(host) > 253 or not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in host.split(".")
            ):
                raise ConfigurationError("host") from None
        data["host"] = host
        data["port"] = integer(values.get("port"), "port", 1, 65535)
    elif transport == "serial":
        serial_path = str(values.get("serial_path") or "").strip()
        if not serial_path or "://" in serial_path or any(ord(char) < 32 for char in serial_path):
            raise ConfigurationError("serial_path")
        baudrate = integer(values.get("baudrate"), "baudrate", 300, 19200)
        if baudrate not in BAUD_RATES:
            raise ConfigurationError("baudrate")
        data.update(serial_path=serial_path, baudrate=baudrate)
    else:
        raise ConfigurationError("transport")
    return name, data


def endpoint_key(data: Mapping[str, Any]) -> str:
    """Identify the physical master to prevent concurrent duplicate setup."""
    if data["transport"] == "tcp":
        return f"tcp:[{data['host']}]:{data['port']}"
    return f"serial:{data['serial_path']}"


def meter_data(values: Mapping[str, Any]) -> dict[str, Any]:
    """Validate address, model and the optional eight-digit header ID."""
    name = str(values.get("name") or "").strip()
    if not name:
        raise ConfigurationError("name")
    address = integer(values.get("address"), "address", 0, 250)
    model = str(values.get("model") or "").strip().lower()
    model = re.sub(r"[\s_-]+", "", model)
    model = {"403": "multical_403", "multical403": "multical_403",
             "603": "multical_603", "multical603": "multical_603"}.get(model)
    if model not in MODELS:
        raise ConfigurationError("model")
    raw_id = values.get("mbus_id")
    if isinstance(raw_id, float) and raw_id.is_integer():
        raw_id = int(raw_id)
    mbus_id = "" if raw_id is None else str(raw_id).strip()
    if mbus_id and not re.fullmatch(r"[0-9]{1,8}", mbus_id):
        raise ConfigurationError("mbus_id")
    return {"name": name, "address": address, "model": model,
            "mbus_id": mbus_id.zfill(8) if mbus_id else None}


def load_meter_workbook(path: Path) -> list[dict[str, Any]]:
    """Read the first worksheet and reject oversize or invalid imports."""
    try:
        if path.stat().st_size > 5 * 1024 * 1024:
            raise WorkbookError("file_too_large")
        with ZipFile(path) as archive:
            archive_files = archive.infolist()
            if len(archive_files) > 512 or sum(item.file_size for item in archive_files) > 16 * 1024 * 1024:
                raise WorkbookError("file_too_large")
        # HA uploads can be saved to extensionless temporary paths.
        with path.open("rb") as stream:
            book = load_workbook(stream, read_only=True, data_only=True, keep_links=False)
            try:
                return _workbook_rows(book.worksheets[0])
            finally:
                book.close()
    except (BadZipFile, OSError, ValueError, KeyError, IndexError, ParseError, InvalidFileException) as err:
        if isinstance(err, WorkbookError):
            raise
        raise WorkbookError("invalid_file") from err


def _workbook_rows(sheet) -> list[dict[str, Any]]:
    if (sheet.max_column or 0) > 32 or (sheet.max_row or 0) > 252:
        raise WorkbookError("file_too_large")
    records = sheet.iter_rows(values_only=True)
    headings = {}
    for index, cell in enumerate(next(records, ())):
        key = _HEADINGS.get(str(cell).strip().casefold())
        if key is not None:
            if key in headings:
                raise WorkbookError("invalid_headers")
            headings[key] = index
    if not {"name", "address", "model"} <= headings.keys():
        raise WorkbookError("invalid_headers")

    meters = []
    configured = set()
    for index, cells in enumerate(records, 2):
        if index > 252:
            raise WorkbookError("file_too_large")
        if not any(value not in (None, "") for value in cells):
            continue
        fields = {
            key: cells[column] if column < len(cells) else None
            for key, column in headings.items()
        }
        try:
            meter = meter_data(fields)
        except ConfigurationError as err:
            raise WorkbookError(f"invalid_row:{index}:{err.field}") from err
        if meter["address"] in configured:
            raise WorkbookError(f"duplicate_address:{index}")
        configured.add(meter["address"])
        meters.append(meter)
    if not meters:
        raise WorkbookError("no_rows")
    return meters
