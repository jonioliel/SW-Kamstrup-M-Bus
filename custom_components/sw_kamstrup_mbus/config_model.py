"""Validate gateway settings and import primary-address meter rosters."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from io import SEEK_END, BytesIO
from ipaddress import ip_address
from itertools import islice
from math import isfinite
from pathlib import Path
import re
from typing import Any
from unicodedata import normalize
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from .const import (
    BAUD_RATES,
    COOLING_REGISTERS,
    DEFAULT_MULTIPLIER,
    DEFAULT_MULTIPLIER_TARGET,
    DEFAULT_SCAN_INTERVAL,
    ETC_II_PORT,
    ETC_II_REGISTER_FORMATS,
    ETC_II_UNIT,
    MODELS,
    MULTIPLIER_TARGETS,
    TRANSPORT_ETC_II,
)

_HEADINGS = {
    "name": "name",
    "meter name": "name",
    "שם": "name",
    "שם מונה": "name",
    "שם דייר": "name",
    "address": "address",
    "primary address": "address",
    "m-bus address": "address",
    "primary m-bus address": "address",
    "כתובת": "address",
    "כתובת מונה": "address",
    "כתובת ראשית": "address",
    "model": "model",
    "meter model": "model",
    "דגם": "model",
    "דגם מונה": "model",
    "סוג מונה": "model",
    "סוג מונה (type)": "model",
    "mbus_id": "mbus_id",
    "m-bus id": "mbus_id",
    "multiplier": "multiplier",
    "מכפיל": "multiplier",
}
_REQUIRED_HEADINGS = {"name", "address", "model"}
_HEADER_SCAN_ROWS = 128
_HEADER_SCAN_COLUMNS = 128
_MAX_WORKSHEET_ROWS = 4096
_MAX_ROSTER_ROWS = 1000
MAX_WORKBOOK_BYTES = 5 * 1024 * 1024
_DIRECTION_MARKS = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
_TYPE_CODE = re.compile(r"403[a-z][a-z0-9][0-9]{4}|603[abcdefghmsu][0-9]{3}")
_ENERGY2_MULTIPLIER = re.compile(r"אנרגיי?ה 2 (?:פי (?P<factor>\S+)|(?:ללא|בלי) מכפיל)")


class ConfigurationError(ValueError):
    """Identify an invalid field for the Home Assistant form."""

    def __init__(self, field: str, code: str | None = None) -> None:
        self.field = field
        self.code = code if code is not None else f"invalid_{field}"
        super().__init__(field)


class WorkbookError(ValueError):
    """Reject a malformed workbook before changing any entries."""


@dataclass(frozen=True)
class WorkbookMeter:
    """Keep each validated meter's source for the import preview."""

    data: dict[str, Any]
    sheet: str
    row: int
    multiplier_provided: bool = False


@dataclass(frozen=True)
class WorkbookIssue:
    """Describe a skipped row without retaining invalid cell contents."""

    sheet: str
    row: int
    code: str
    field: str | None = None


@dataclass(frozen=True)
class WorkbookImport:
    """Retain the valid rows and issues from the workbook."""

    meters: list[WorkbookMeter]
    issues: list[WorkbookIssue]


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
    if transport in ("tcp", TRANSPORT_ETC_II):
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
        data["port"] = integer(
            values.get("port", ETC_II_PORT if transport == TRANSPORT_ETC_II else None),
            "port",
            1,
            65535,
        )
        if transport == TRANSPORT_ETC_II:
            data["gateway_unit"] = integer(values.get("gateway_unit", ETC_II_UNIT), "gateway_unit", 1, 247)
            cooling_register = values.get("cooling_register", "unassigned")
            if cooling_register not in COOLING_REGISTERS:
                raise ConfigurationError("cooling_register")
            data["cooling_register"] = cooling_register
            register_format = values.get("register_format", "auto")
            if register_format not in ETC_II_REGISTER_FORMATS:
                raise ConfigurationError("register_format")
            data["register_format"] = register_format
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
    if data["transport"] in ("tcp", TRANSPORT_ETC_II):
        return f"tcp:[{data['host']}]:{data['port']}"
    return f"serial:{data['serial_path']}"


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _meter_multiplier(value: Any) -> float:
    if _is_blank(value):
        return DEFAULT_MULTIPLIER
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ConfigurationError("multiplier")
    try:
        multiplier = float(value)
    except (ValueError, OverflowError) as err:
        raise ConfigurationError("multiplier") from err
    if not isfinite(multiplier) or multiplier <= 0:
        raise ConfigurationError("multiplier")
    return multiplier


def meter_data(values: Mapping[str, Any]) -> dict[str, Any]:
    """Validate address, model, optional header ID and reading multiplier."""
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
    multiplier = _meter_multiplier(values.get("multiplier"))
    multiplier_target = values.get("multiplier_target", DEFAULT_MULTIPLIER_TARGET)
    if multiplier_target not in MULTIPLIER_TARGETS:
        raise ConfigurationError("multiplier_target")
    return {
        "name": name,
        "address": address,
        "model": model,
        "mbus_id": mbus_id.zfill(8) if mbus_id else None,
        "multiplier": multiplier,
        "multiplier_target": multiplier_target,
    }


@contextmanager
def _open_meter_workbook(source: Path | bytes) -> Iterator[Workbook]:
    """Open a size-checked workbook from an upload or a local file."""
    try:
        # Read from a stream because HA may store uploads without an extension.
        with (BytesIO(source) if isinstance(source, bytes) else source.open("rb")) as stream:
            if stream.seek(0, SEEK_END) > MAX_WORKBOOK_BYTES:
                raise WorkbookError("file_too_large")
            with ZipFile(stream) as archive:
                archive_files = archive.infolist()
                if len(archive_files) > 512 or sum(item.file_size for item in archive_files) > 16 * 1024 * 1024:
                    raise WorkbookError("file_too_large")
            stream.seek(0)
            book = load_workbook(stream, read_only=True, data_only=True, keep_links=False)
            try:
                yield book
            finally:
                book.close()
    except WorkbookError:
        raise
    except (BadZipFile, OSError, ValueError, KeyError, IndexError, ParseError, InvalidFileException) as err:
        raise WorkbookError("invalid_file") from err


def list_meter_worksheets(source: Path | bytes) -> list[str]:
    """List worksheet names in workbook order before validating roster rows."""
    with _open_meter_workbook(source) as book:
        names = [sheet.title for sheet in book.worksheets]
    if not names:
        raise WorkbookError("invalid_sheet")
    return names


def load_meter_workbook(
    source: Path | bytes, *, sheet_name: str | None = None
) -> WorkbookImport:
    """Read meter rosters from the selected worksheet or all worksheets."""
    with _open_meter_workbook(source) as book:
        sheets = book.worksheets
        if sheet_name is not None:
            sheets = [sheet for sheet in sheets if sheet.title == sheet_name]
            if not sheets:
                raise WorkbookError("invalid_sheet")

        meters: list[WorkbookMeter] = []
        issues: list[WorkbookIssue] = []
        has_roster = False
        for sheet in sheets:
            result = _workbook_rows(sheet)
            if result is None:
                continue
            has_roster = True
            meters.extend(result.meters)
            issues.extend(result.issues)
            if len(meters) + len(issues) > _MAX_ROSTER_ROWS:
                raise WorkbookError("file_too_large")
        if not has_roster:
            raise WorkbookError("invalid_headers")
        if not (meters or issues):
            raise WorkbookError("no_rows")
        return WorkbookImport(meters, issues)


def _workbook_model(value: Any) -> str:
    """Reduce a meter's printed type code to its supported model family."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    code = _DIRECTION_MARKS.sub("", normalize("NFKC", str(value))).casefold()
    code = re.sub(r"[\s_\-‐‑–—®]+", "", code).removeprefix("kamstrup").removeprefix("multical")
    # Some rosters use Cyrillic С in place of Latin C in the 603 code.
    code = code.replace("с", "c")
    return code[:3] if _TYPE_CODE.fullmatch(code) else code


def _workbook_multiplier(value: Any) -> tuple[Any, str]:
    """Read Energy 2 annotations alongside ordinary numeric workbook cells."""
    if isinstance(value, str):
        label = " ".join(_DIRECTION_MARKS.sub("", normalize("NFKC", value)).split())
        if match := _ENERGY2_MULTIPLIER.fullmatch(label):
            return match.group("factor") or DEFAULT_MULTIPLIER, "energy2"
    return value, DEFAULT_MULTIPLIER_TARGET


def _workbook_rows(sheet) -> WorkbookImport | None:
    # Read the worksheet's cells even if its stored dimensions are inaccurate.
    sheet.reset_dimensions()
    records = enumerate(sheet.iter_rows(max_col=_HEADER_SCAN_COLUMNS, values_only=True), 1)
    issues: list[WorkbookIssue] = []
    for row, cells in islice(records, _HEADER_SCAN_ROWS):
        headings: dict[str, int] = {}
        repeated: set[str] = set()
        for column, value in enumerate(cells):
            if not isinstance(value, str):
                continue
            label = _DIRECTION_MARKS.sub("", normalize("NFKC", value))
            key = _HEADINGS.get(" ".join(label.casefold().split()))
            if key is not None:
                if key in headings:
                    repeated.add(key)
                headings[key] = column
        if _REQUIRED_HEADINGS <= headings.keys():
            if not repeated:
                break
            issues.extend(
                WorkbookIssue(sheet.title, row, "invalid_headers", field)
                for field in sorted(repeated)
            )
    else:
        return WorkbookImport([], issues) if issues else None

    meters: list[WorkbookMeter] = []
    for row, cells in records:
        if row > _MAX_WORKSHEET_ROWS:
            raise WorkbookError("file_too_large")
        fields = {key: cells[column] for key, column in headings.items()}
        if all(_is_blank(value) for value in fields.values()):
            continue
        if len(meters) + len(issues) >= _MAX_ROSTER_ROWS:
            raise WorkbookError("file_too_large")
        fields["model"] = _workbook_model(fields["model"])
        raw_multiplier = fields.get("multiplier")
        fields["multiplier"], fields["multiplier_target"] = _workbook_multiplier(raw_multiplier)
        try:
            meter = meter_data(fields)
        except ConfigurationError as err:
            issues.append(WorkbookIssue(sheet.title, row, "invalid_row", err.field))
        else:
            meters.append(
                WorkbookMeter(
                    meter, sheet.title, row, multiplier_provided=not _is_blank(raw_multiplier)
                )
            )
    return WorkbookImport(meters, issues)
