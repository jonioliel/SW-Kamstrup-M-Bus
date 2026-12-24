"""Decode the current values of a wired Kamstrup MULTICAL M-Bus response."""

from dataclasses import dataclass, replace
from math import isfinite
from struct import unpack

from .const import DEFAULT_MULTIPLIER, DEFAULT_MULTIPLIER_TARGET


_ENERGY_FIELDS = {"cooling_energy", "heating_energy", "etc_energy_1", "etc_energy_2"}


class DecodeError(ValueError):
    """The telegram cannot be interpreted as a response from this meter."""


@dataclass(frozen=True)
class MeterReading:
    """A meter's reported identity, status and available readings in HA units."""

    mbus_id: str | None
    serial_number: str | None
    model: str | None
    medium: int | None
    status: int | None
    values: dict[str, int | float]
    register_format: str | None = None

    def with_multiplier(
        self,
        multiplier: float,
        target: str = DEFAULT_MULTIPLIER_TARGET,
        *,
        cooling_register: str | None = None,
    ) -> "MeterReading":
        """Apply the meter factor to the selected energy counters in kWh."""
        if multiplier == DEFAULT_MULTIPLIER:
            return self

        fields = _ENERGY_FIELDS
        if target == "energy2":
            fields = {"etc_energy_2"}
            if cooling_register == "energy2":
                fields.add("cooling_energy")

        values = self.values.copy()
        for field in fields & values.keys():
            adjusted = values[field] * multiplier
            if isfinite(adjusted):
                values[field] = adjusted
            else:
                del values[field]
        return replace(self, values=values)


@dataclass(frozen=True)
class _Record:
    coding: int
    function: int
    storage: int
    tariff: int
    subunit: int
    vib: bytes
    data: bytes


# Kamstrup 55121890, sections 4.1 and 4.3–4.5. Version 0x3D is the 603M.
_MODELS = {0x34: "multical_403", 0x35: "multical_603", 0x3D: "multical_603"}
_COOLING_MEDIA = {0x0A, 0x0B}
_HEATING_MEDIA = {0x04, 0x0C}
_COMBINED_MEDIUM = 0x0D
_MEDIA_WITH_COOLING = _COOLING_MEDIA | {_COMBINED_MEDIUM}
_KNOWN_MEDIA = _MEDIA_WITH_COOLING | _HEATING_MEDIA | {0x06, 0x16}

# EN 13757 DIF, from no data through 12-digit BCD. Coding 0xD uses LVAR.
_FIXED_LENGTHS = (0, 1, 2, 3, 4, 4, 6, 8, 0, 1, 2, 3, 4, 0, 6)
_INTEGER_CODINGS = {1, 2, 3, 4, 6, 7}
_BCD_CODINGS = {9, 10, 11, 12, 14}
_COOLING_SUFFIXES = {b"\x3c", b"\xff\x02"}
_OTHER_COUNTERS = {"volume", "volume_2", "operating_hours", "error_hours"}
_ENERGY_EXTENDED_SCALE = {
    0x00: 100,
    0x01: 1_000,
    0x08: 100 / 3.6,
    0x09: 1_000 / 3.6,
    # Gcal using the International Table calorie (1 Gcal = 1,163 kWh).
    0x0C: 0.1163,
    0x0D: 1.163,
    0x0E: 11.63,
    0x0F: 116.3,
}


def _bcd(data: bytes) -> str | None:
    digits = data[::-1].hex()
    return digits if digits.isdigit() else None


def _payload(frame: bytes) -> bytes:
    if (
        len(frame) < 21
        or frame[0] != 0x68
        or frame[1] != frame[2]
        or frame[3] != 0x68
        or len(frame) != frame[1] + 6
        or frame[-1] != 0x16
        or (sum(frame[4:-2]) & 0xFF) != frame[-2]
    ):
        raise DecodeError("Invalid M-Bus long frame")
    if (frame[4] & 0xCF) != 0x08 or frame[6] != 0x72:
        raise DecodeError("Expected a mode 1 variable-data M-Bus response")
    return frame[7:-2]


def _read_records(data: bytes) -> tuple[list[_Record], bool]:
    cursor = 0
    records = []

    def take(length: int) -> bytes:
        nonlocal cursor
        end = cursor + length
        if end > len(data):
            raise DecodeError("Truncated M-Bus data record")
        field = data[cursor:end]
        cursor = end
        return field

    def extensions(previous: int) -> bytes:
        fields = bytearray()
        while previous & 0x80:
            if len(fields) == 10:
                raise DecodeError("M-Bus data record has too many extension bytes")
            previous = take(1)[0]
            fields.append(previous)
        return bytes(fields)

    while cursor < len(data):
        dif = take(1)[0]
        if dif == 0x2F:  # Idle filler
            continue
        if dif in (0x0F, 0x1F):  # Any remaining bytes belong to the manufacturer.
            return records, dif == 0x1F
        coding = dif & 0x0F
        if coding == 0x0F:
            raise DecodeError("Unsupported special M-Bus DIF")
        storage = (dif >> 6) & 1
        tariff = subunit = 0
        for index, dife in enumerate(extensions(dif)):
            storage |= (dife & 0x0F) << (1 + 4 * index)
            tariff |= ((dife >> 4) & 3) << (2 * index)
            subunit |= ((dife >> 6) & 1) << index

        vif = take(1)[0]
        label = take(take(1)[0]) if (vif & 0x7F) == 0x7C else b""
        vib = bytes((vif,)) + label + extensions(vif)
        length = _FIXED_LENGTHS[coding]
        if coding == 0x0D:
            lvar = take(1)[0]
            if lvar >= 0xFB:
                raise DecodeError("Unsupported M-Bus variable record length")
            length = lvar if lvar < 0xC0 else lvar & 0x0F
        value = take(length)
        records.append(_Record(coding, (dif >> 4) & 3, storage, tariff, subunit, vib, value))
    return records, False


def has_more_records(frame: bytes) -> bool:
    """Return whether a variable-data response asks for a continuation."""
    return _read_records(_payload(frame)[12:])[1]


def _numeric(record: _Record, *, signed: bool = True) -> int | float | None:
    if record.coding in _INTEGER_CODINGS:
        return int.from_bytes(record.data, "little", signed=signed)
    if record.coding in _BCD_CODINGS:
        digits = _bcd(record.data)
        return int(digits) if digits is not None else None
    if record.coding == 5:
        value = unpack("<f", record.data)[0]
        return value if isfinite(value) else None
    return None


def _energy(vib: bytes) -> tuple[float, bytes] | None:
    """Return kWh per count and the qualifier, if the unit is an energy unit."""
    primary = vib[0] & 0x7F
    if primary <= 0x07:  # 10^(n-3) Wh
        return 10 ** (primary - 6), vib[1:]
    if primary <= 0x0F:  # 10^n J
        return 10 ** (primary - 8) / 3_600_000, vib[1:]
    if vib[0] == 0xFB:
        scale = _ENERGY_EXTENDED_SCALE.get(vib[1] & 0x7F)
        if scale is not None:
            return scale, vib[2:]
    return None


def _measurement(vib: bytes, function: int) -> tuple[str, float] | None:
    if function == 3 and vib == b"\x22":
        return "error_hours", 1
    if function != 0:
        return None
    if vib in (b"\xff\x22", b"\xfd\x17"):
        return "info_code", 1
    if vib == b"\x22":
        return "operating_hours", 1
    if vib == b"\xfb\x28":
        return "thermal_power", 100
    if vib == b"\xd9\xff\x0b":
        return "temperature_3", 0.01
    if vib == b"\xdd\xff\x0c":
        return "temperature_4", 0.01

    primary, qualifier = vib[0] & 0x7F, vib[1:]
    if 0x10 <= primary <= 0x17:
        if not qualifier:
            return "volume", 10 ** (primary - 0x16)
        if qualifier == b"\xff\x09":
            return "volume_2", 10 ** (primary - 0x16)
    if 0x38 <= primary <= 0x3F:
        if not qualifier:
            return "volume_flow", 10 ** (primary - 0x3E)
        if qualifier == b"\xff\x0d":
            return "volume_flow_2", 10 ** (primary - 0x3E)
    if 0x68 <= primary <= 0x6B:
        if qualifier == b"\xff\x1e":
            return "pressure_1", 10 ** (primary - 0x6B)
        if qualifier == b"\xff\x1f":
            return "pressure_2", 10 ** (primary - 0x6B)
    if qualifier:
        return None
    if 0x28 <= primary <= 0x2F:
        return "thermal_power", 10 ** (primary - 0x2E)
    if 0x30 <= primary <= 0x37:
        return "thermal_power", 10 ** (primary - 0x30) / 3_600_000
    if 0x58 <= primary <= 0x63:
        temperatures = ("flow_temperature", "return_temperature", "temperature_difference")
        name = temperatures[(primary - 0x58) // 4]
        return name, 10 ** ((primary & 3) - 3)
    return None


def _current_measurements(
    records: list[_Record], model: str, medium: int
) -> tuple[str | None, dict[str, int | float]]:
    values: dict[str, int | float] = {}
    ambiguous = set()
    serial_numbers = set()
    plain_energy: list[float | None] = []
    qualified_cooling = False
    module_reported = False

    def add(key: str, value: int | float) -> None:
        if key in values and values[key] != value:
            ambiguous.add(key)
        values[key] = value

    for record in records:
        if record.storage or record.tariff or record.subunit:
            continue
        if record.function == 0:
            if record.vib == b"\x78" and record.coding == 0x0C:
                serial = _bcd(record.data)
                if serial is not None:
                    serial_numbers.add(serial)
                continue
            if record.vib == b"\xff\x16":
                config = _numeric(record)
                if isinstance(config, int) and config // 100_000 in (20, 21, 22):
                    module_reported = True
                continue
            energy = _energy(record.vib)
            if energy is not None:
                scale, extension = energy
                value = _numeric(record)
                scaled_value = scale * value if value is not None and value >= 0 else None
                if not extension:
                    plain_energy.append(scaled_value)
                elif extension in _COOLING_SUFFIXES and medium in _MEDIA_WITH_COOLING:
                    qualified_cooling = True
                    if scaled_value is not None:
                        add("cooling_energy", scaled_value)
                continue
        if (measurement := _measurement(record.vib, record.function)) is None:
            continue
        key, scale = measurement
        value = _numeric(record, signed=key != "info_code")
        if value is not None and (key not in _OTHER_COUNTERS or value >= 0):
            add(key, value * scale)

    if len(plain_energy) == 1 and (energy := plain_energy[0]) is not None:
        if medium in _COOLING_MEDIA:
            if not qualified_cooling:
                add("cooling_energy", energy)
        elif medium in _HEATING_MEDIA or (
            medium == _COMBINED_MEDIUM
            and (model == "multical_403" or module_reported or qualified_cooling)
        ):
            # The integrated 603 interface's fixed profile lists E1 and E3 but
            # does not document an unqualified energy record on its own.
            add("heating_energy", energy)
    serial_number = next(iter(serial_numbers)) if len(serial_numbers) == 1 else None
    return serial_number, {key: value for key, value in values.items() if key not in ambiguous}


def decode_meter(
    frames: tuple[bytes, ...], *, expected_model: str, expected_mbus_id: str | None = None
) -> MeterReading:
    """Decode a complete readout, with strict identity checks on every frame."""
    if not frames:
        raise DecodeError("No M-Bus response received")
    records = []
    identity = None
    status = 0
    for index, frame in enumerate(frames):
        payload = _payload(frame)
        mbus_id = _bcd(payload[:4])
        version, medium = payload[6:8]
        model = _MODELS.get(version)
        if payload[4:6] != b"\x2d\x2c" or model is None or model != expected_model:
            raise DecodeError("M-Bus response is from another meter model")
        if mbus_id is None or (expected_mbus_id is not None and expected_mbus_id != mbus_id):
            raise DecodeError("M-Bus response has an unexpected meter ID")
        if medium not in _KNOWN_MEDIA:
            raise DecodeError("Unsupported Kamstrup M-Bus medium")
        if identity is not None and identity != (mbus_id, version, medium):
            raise DecodeError("M-Bus meter identity changed between frames")
        identity = (mbus_id, version, medium)
        status |= payload[9]
        frame_records, more = _read_records(payload[12:])
        if more != (index < len(frames) - 1):
            raise DecodeError("Unexpected M-Bus continuation state")
        records.extend(frame_records)
    serial_number, values = _current_measurements(records, model, medium)
    return MeterReading(mbus_id, serial_number, model, medium, status, values)
