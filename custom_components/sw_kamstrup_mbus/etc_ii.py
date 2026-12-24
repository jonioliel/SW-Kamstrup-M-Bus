"""Read the SATEC ETC II Modbus register profile for wired M-Bus meters."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from math import isfinite
from struct import unpack
from typing import TYPE_CHECKING, Any

from .const import ETC_II_MAX_ADDRESS
from .decoder import DecodeError, MeterReading, _MODELS
from .mbus import MBusError

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from modbus_connection import ModbusUnit

# ETC II Installation and Operation Manual, Appendix A.5–A.6.
_BASE_REGISTER = 50000
_ADDRESS_STRIDE = 64
_REGISTER_COUNT = 30
_UNAVAILABLE_INTEGER = 0xFFFFFFFF
_UNAVAILABLE_FLOAT = 0xBF800000  # IEEE-754 -1.0
_KAMSTRUP = 0x2C2D
# Name, register offset, scale from IEEE engineering value, and fixed-point
# count step. The ETC II appendix specifies 10 W/count for power and 0.1
# engineering units/count for the remaining measurements.
_MEASUREMENT_FIELDS = (
    ("etc_energy_1", 10, 1, 0.1),
    ("etc_energy_2", 12, 1, 0.1),
    ("thermal_power", 14, 0.001, 0.01),
    ("volume", 16, 1, 0.1),
    ("volume_flow", 18, 1, 0.1),
    ("flow_temperature", 20, 1, 0.1),
    ("return_temperature", 22, 1, 0.1),
    ("temperature_difference", 24, 1, 0.1),
)
_COUNTERS = {"etc_energy_1", "etc_energy_2", "volume"}
_COOLING_FIELDS = {"energy1": "etc_energy_1", "energy2": "etc_energy_2"}


class EtcIIAddressError(DecodeError):
    """An ETC II block does not identify the requested downstream meter."""

    def __init__(self, expected: int, address_words: tuple[int, int]) -> None:
        self.address_words = address_words
        if address_words in ((0, 0), (0xFFFF, 0xFFFF)):
            self.error_code = "etc_ii_address_unreported"
            detail = "ETC II register block reports no M-Bus address"
        else:
            self.error_code = "etc_ii_address_mismatch"
            detail = "ETC II register block has an unexpected M-Bus address"
        super().__init__(f"{detail} (expected {expected}, words {address_words})")


def _ieee_float(raw: int) -> float:
    return unpack(">f", raw.to_bytes(4, "big"))[0]


def _reported_format(words: Sequence[int]) -> str | None:
    """Distinguish fixed-point wire counts from genuine IEEE measurements."""
    fixed_point = False
    float32 = False
    for raw, (_, _, scale, step) in zip(words, _MEASUREMENT_FIELDS, strict=True):
        if raw in (0, _UNAVAILABLE_INTEGER, _UNAVAILABLE_FLOAT):
            continue
        # Small positive integers are IEEE subnormals. Small negative integers
        # occupy the negative NaN range. Neither is a real reading of this meter.
        if 0 < raw < 0x00800000 or 0xFFFF0000 <= raw < _UNAVAILABLE_INTEGER:
            fixed_point = True
            continue
        value = _ieee_float(raw)
        if isfinite(value) and abs(value * scale) >= step / 2:
            float32 = True
    if fixed_point and float32:
        raise DecodeError("ETC II register block has conflicting numeric format evidence")
    if fixed_point:
        return "fixed_point"
    if float32:
        return "float32"
    return None


def _register_base(address: int) -> int:
    if type(address) is not int or not 1 <= address <= ETC_II_MAX_ADDRESS:
        raise DecodeError(f"ETC II M-Bus addresses must be between 1 and {ETC_II_MAX_ADDRESS}")
    return _BASE_REGISTER + _ADDRESS_STRIDE * (address - 1)


def _decimal_meter_number(value: int) -> str | None:
    if value <= 99_999_999:
        return f"{value:08d}"
    return None


def _meter_model(manufacturer: int, version: int, expected_model: str) -> str | None:
    if manufacturer == _KAMSTRUP:
        model = _MODELS.get(version)
        if model is not None and model != expected_model:
            raise DecodeError("ETC II register block is from another meter model")
        return model

    # Recognize a different manufacturer only if the block carries a valid
    # EN 13757 manufacturer code (three encoded letters).
    if manufacturer < 0x8000 and all(
        1 <= ((manufacturer >> shift) & 0x1F) <= 26 for shift in (10, 5, 0)
    ):
        raise DecodeError("ETC II register block is from another meter manufacturer")
    return None


def decode_etc_ii(
    registers: Sequence[int],
    *,
    address: int,
    expected_model: str,
    expected_mbus_id: str | None = None,
    cooling_register: str = "unassigned",
    register_format: str = "auto",
) -> MeterReading:
    """Decode one ETC II register block, using ADDRESS to identify word order."""
    _register_base(address)
    if len(registers) != _REGISTER_COUNT or any(
        type(word) is not int or not 0 <= word <= 0xFFFF for word in registers
    ):
        raise DecodeError("Invalid ETC II register block")

    if (registers[0], registers[1]) == (0, address):
        low_word_first = 0
    elif (registers[0], registers[1]) == (address, 0):
        low_word_first = 1
    else:
        raise EtcIIAddressError(address, (registers[0], registers[1]))

    def uint32(offset: int) -> int:
        high = registers[offset + low_word_first]
        low = registers[offset + (1 - low_word_first)]
        return (high << 16) | low

    mbus_id = _decimal_meter_number(uint32(2))
    if expected_mbus_id is not None and mbus_id != expected_mbus_id:
        raise DecodeError("ETC II register block has an unexpected meter ID")
    model = _meter_model(uint32(4), uint32(6), expected_model)
    state = uint32(8)

    words = [uint32(offset) for _, offset, _, _ in _MEASUREMENT_FIELDS]
    encoding = _reported_format(words) if register_format == "auto" else register_format
    values: dict[str, int | float] = {}
    for raw, (field, _, float_scale, fixed_step) in zip(words, _MEASUREMENT_FIELDS, strict=True):
        if raw in (_UNAVAILABLE_INTEGER, _UNAVAILABLE_FLOAT):
            continue
        if encoding == "fixed_point":
            signed = raw - (1 << 32) if raw & (1 << 31) else raw
            value = signed * fixed_step
        elif encoding == "float32":
            value = _ieee_float(raw) * float_scale
        elif raw == 0:
            value = 0.0
        else:
            continue
        if isfinite(value) and (field not in _COUNTERS or value >= 0):
            values[field] = value

    if not values:
        raise DecodeError("ETC II register block has no usable meter measurements")

    cooling_field = _COOLING_FIELDS.get(cooling_register)
    if cooling_field is not None and cooling_field in values:
        values["cooling_energy"] = values[cooling_field]

    error_flags = uint32(28)
    if error_flags != _UNAVAILABLE_INTEGER:
        values["info_code"] = error_flags
    return MeterReading(
        mbus_id=mbus_id,
        serial_number=_decimal_meter_number(uint32(26)),
        model=model,
        medium=None,
        status=None if state == _UNAVAILABLE_INTEGER else state,
        values=values,
        register_format=encoding,
    )


def get_etc_ii_unit(hass: HomeAssistant, entry: ConfigEntry) -> ModbusUnit:
    """Hold the shared Modbus unit for the lifetime of the gateway entry."""
    from homeassistant.components.modbus import async_get_unit
    from modbus_connection import ModbusTcpParams

    gateway = entry.data
    params = ModbusTcpParams(host=gateway["host"], port=gateway["port"])
    return async_get_unit(hass, entry, params, gateway["gateway_unit"])


async def async_read_etc_ii(
    hass: HomeAssistant,
    gateway: Mapping[str, Any],
    *,
    address: int,
    expected_model: str,
    expected_mbus_id: str | None = None,
    unit: ModbusUnit | None = None,
) -> MeterReading:
    """Read one meter over Home Assistant's shared Modbus TCP connection."""
    from homeassistant.exceptions import HomeAssistantError
    from modbus_connection import ModbusError

    base = _register_base(address)
    try:
        if unit is not None:
            registers = await unit.read_holding_registers(base, _REGISTER_COUNT)
        else:
            from homeassistant.components.modbus import async_get_temporary_unit
            from modbus_connection import ModbusTcpParams

            params = ModbusTcpParams(host=gateway["host"], port=gateway["port"])
            async with async_get_temporary_unit(hass, params, gateway["gateway_unit"]) as probe_unit:
                registers = await probe_unit.read_holding_registers(base, _REGISTER_COUNT)
    except (HomeAssistantError, ModbusError, OSError) as err:
        raise MBusError(f"ETC II Modbus read failed: {err}") from err
    return decode_etc_ii(
        registers,
        address=address,
        expected_model=expected_model,
        expected_mbus_id=expected_mbus_id,
        cooling_register=gateway.get("cooling_register", "unassigned"),
        register_format=gateway.get("register_format", "auto"),
    )
