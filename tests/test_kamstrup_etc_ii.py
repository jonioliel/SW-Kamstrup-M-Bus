"""Check the ETC II register mapping and shared Modbus read without Home Assistant."""

import asyncio
from contextlib import asynccontextmanager
from struct import pack, unpack
import sys
from types import SimpleNamespace

import pytest

from custom_components.sw_kamstrup_mbus.decoder import DecodeError
from custom_components.sw_kamstrup_mbus.etc_ii import (
    EtcIIAddressError,
    async_read_etc_ii,
    decode_etc_ii,
    get_etc_ii_unit,
)
from custom_components.sw_kamstrup_mbus.mbus import MBusError


def _profile(address=5, *, low_word_first=False, overrides=None):
    # Appendix A.6, in ascending physical register order.
    fields = [
        address, 123456, 0x2C2D, 0x34, 0x10,
        123.5, 42.75, -1250.0, 64.5, 0.25, 9.5, 12.0, -2.5,
        98765432, 0x100,
    ]
    for offset, value in (overrides or {}).items():
        fields[offset // 2] = value

    words = []
    for value in fields:
        if isinstance(value, float):
            encoded = pack(">f", value)
        else:
            encoded = pack(">I", value & 0xFFFFFFFF)
        pair = unpack(">HH", encoded)
        words.extend(reversed(pair) if low_word_first else pair)
    return words


@pytest.mark.parametrize("low_word_first", [False, True])
@pytest.mark.parametrize("cooling_register", ["unassigned", "energy1", "energy2"])
def test_profile_word_order_scaling_and_configured_cooling(low_word_first, cooling_register):
    reading = decode_etc_ii(
        _profile(low_word_first=low_word_first),
        address=5,
        expected_model="multical_403",
        expected_mbus_id="00123456",
        cooling_register=cooling_register,
    )

    assert reading.mbus_id == "00123456"
    assert reading.serial_number == "98765432"
    assert reading.model == "multical_403"
    assert reading.medium is None
    assert reading.status == 0x10
    assert reading.register_format == "float32"
    expected_values = {
        "etc_energy_1": 123.5,
        "etc_energy_2": 42.75,
        "thermal_power": -1.25,
        "volume": 64.5,
        "volume_flow": 0.25,
        "flow_temperature": 9.5,
        "return_temperature": 12,
        "temperature_difference": -2.5,
        "info_code": 256,
    }
    if cooling_register != "unassigned":
        expected_values["cooling_energy"] = {"energy1": 123.5, "energy2": 42.75}[cooling_register]
    assert reading.values == pytest.approx(expected_values)


@pytest.mark.parametrize("low_word_first", [False, True])
def test_fixed_point_meter_values_match_register_scaling(low_word_first):
    registers = _profile(
        low_word_first=low_word_first,
        overrides={
            10: 39114,  # Live raw count previously rendered as 5.48103881336009e-41 kWh.
            12: 0,
            14: -125,
            16: 645,
            18: 3,
            20: -1,
            22: 120,
            24: -25,
        },
    )

    reading = decode_etc_ii(
        registers,
        address=5,
        expected_model="multical_403",
        expected_mbus_id="00123456",
        cooling_register="energy1",
    )

    assert reading.mbus_id == "00123456"
    assert reading.model == "multical_403"
    assert reading.register_format == "fixed_point"
    assert reading.values == pytest.approx({
        "etc_energy_1": 3911.4,
        "etc_energy_2": 0,
        "thermal_power": -1.25,
        "volume": 64.5,
        "volume_flow": 0.3,
        "return_temperature": 12,
        "temperature_difference": -2.5,
        "cooling_energy": 3911.4,
        "info_code": 256,
    })


def test_zero_and_unavailable_fields_leave_register_format_undetermined():
    reading = decode_etc_ii(
        _profile(overrides={10: 0, 12: -1, 14: 0, 16: 0, 18: 0, 20: -1, 22: -1, 24: -1}),
        address=5,
        expected_model="multical_403",
        cooling_register="energy2",
    )

    assert reading.register_format is None
    assert reading.values == {
        "etc_energy_1": 0,
        "thermal_power": 0,
        "volume": 0,
        "volume_flow": 0,
        "info_code": 256,
    }


def test_explicit_fixed_point_decodes_large_counter_without_subnormal_values():
    reading = decode_etc_ii(
        _profile(overrides={10: 0x01000000, 12: 0, 14: 0, 16: 0, 18: 0, 20: 0, 22: 0, 24: 0}),
        address=5,
        expected_model="multical_403",
        register_format="fixed_point",
    )

    assert reading.register_format == "fixed_point"
    assert reading.values["etc_energy_1"] == pytest.approx(1_677_721.6)


@pytest.mark.parametrize("energy_words", [-1, 0x01000000])
def test_identity_and_diagnostics_alone_do_not_count_as_a_successful_read(energy_words):
    registers = _profile(overrides={
        10: energy_words, 12: -1, 14: -1, 16: -1,
        18: -1, 20: -1, 22: -1, 24: -1,
    })

    with pytest.raises(DecodeError, match="no usable meter measurements"):
        decode_etc_ii(registers, address=5, expected_model="multical_403")


@pytest.mark.parametrize("nan", [float("nan"), 0xFFC00000], ids=["positive", "negative"])
def test_unavailable_fields_and_nonfinite_floats_are_omitted(nan):
    reading = decode_etc_ii(
        _profile(overrides={
            2: 0xFFFFFFFF,
            4: 0xFFFFFFFF,
            6: 0xFFFFFFFF,
            8: 0xFFFFFFFF,
            10: -1.0,
            12: nan,
            14: float("inf"),
            16: -3.0,
            18: 0.0,
            26: 0xFFFFFFFF,
            28: 0xFFFFFFFF,
        }),
        address=5,
        expected_model="multical_603",
        cooling_register="energy1",
    )

    assert reading.mbus_id is None
    assert reading.serial_number is None
    assert reading.model is None
    assert reading.status is None
    assert reading.register_format == "float32"
    assert reading.values == {
        "volume_flow": 0.0,
        "flow_temperature": 9.5,
        "return_temperature": 12,
        "temperature_difference": -2.5,
    }


def test_known_kamstrup_version_confirms_selected_model():
    reading = decode_etc_ii(_profile(overrides={6: 0x3D}), address=5, expected_model="multical_603")
    assert reading.model == "multical_603"


@pytest.mark.parametrize(
    ("overrides", "expected_mbus_id", "message"),
    [
        ({4: 0x0443}, None, "another meter manufacturer"),  # ABC
        ({6: 0x35}, None, "another meter model"),
        ({}, "00123457", "unexpected meter ID"),
        ({2: 0xFFFFFFFF}, "00123456", "unexpected meter ID"),
    ],
)
def test_mismatched_identities_fail_validation(overrides, expected_mbus_id, message):
    with pytest.raises(DecodeError, match=message):
        decode_etc_ii(
            _profile(overrides=overrides),
            address=5,
            expected_model="multical_403",
            expected_mbus_id=expected_mbus_id,
        )


@pytest.mark.parametrize(
    ("address_words", "error_code"),
    [
        ((0, 0), "etc_ii_address_unreported"),
        ((0xFFFF, 0xFFFF), "etc_ii_address_unreported"),
        ((0, 9), "etc_ii_address_mismatch"),
        ((9, 0), "etc_ii_address_mismatch"),
    ],
)
def test_unreported_and_mismatched_addresses_reject_measurements(address_words, error_code):
    registers = [*address_words, *_profile()[2:]]

    with pytest.raises(EtcIIAddressError) as error:
        decode_etc_ii(registers, address=5, expected_model="multical_403")

    assert isinstance(error.value, DecodeError)
    assert error.value.address_words == address_words
    assert error.value.error_code == error_code


def test_invalid_register_shapes_and_out_of_range_address():
    words = _profile()
    for invalid in (words[:-1], words + [0], [0x10000, *words[1:]], [False, *words[1:]]):
        with pytest.raises(DecodeError, match="Invalid ETC II register block"):
            decode_etc_ii(invalid, address=5, expected_model="multical_403")
    for address in (0, 241, True):
        with pytest.raises(DecodeError, match="between 1 and 240"):
            decode_etc_ii(words, address=address, expected_model="multical_403")


@pytest.mark.parametrize(("address", "base"), [(1, 50000), (2, 50064), (240, 65296)])
@pytest.mark.parametrize("fail", [False, True])
def test_one_holding_register_request_through_shared_unit(monkeypatch, address, base, fail):
    hass = object()
    requests = []

    class ModbusError(Exception):
        pass

    class HomeAssistantError(Exception):
        pass

    async def read_holding_registers(start, count):
        requests.append(("read", start, count))
        if fail:
            raise ModbusError("request timed out")
        return _profile(address=address, low_word_first=True)

    @asynccontextmanager
    async def async_get_temporary_unit(hass_arg, params, unit_id):
        requests.append(("acquire", hass_arg, params.host, params.port, unit_id))
        try:
            yield SimpleNamespace(read_holding_registers=read_holding_registers)
        finally:
            requests.append(("release",))

    monkeypatch.setitem(
        sys.modules,
        "homeassistant.components.modbus",
        SimpleNamespace(async_get_temporary_unit=async_get_temporary_unit),
    )
    monkeypatch.setitem(
        sys.modules, "homeassistant.exceptions", SimpleNamespace(HomeAssistantError=HomeAssistantError)
    )
    monkeypatch.setitem(
        sys.modules,
        "modbus_connection",
        SimpleNamespace(ModbusError=ModbusError, ModbusTcpParams=SimpleNamespace),
    )
    reading = async_read_etc_ii(
        hass,
        {"host": "gateway.local", "port": 1502, "gateway_unit": 11, "cooling_register": "energy2"},
        address=address,
        expected_model="multical_403",
    )
    if fail:
        with pytest.raises(MBusError, match="request timed out"):
            asyncio.run(reading)
    else:
        assert asyncio.run(reading).values["cooling_energy"] == 42.75
    assert requests == [("acquire", hass, "gateway.local", 1502, 11), ("read", base, 30), ("release",)]


def test_gateway_keeps_one_managed_unit_for_successive_polls(monkeypatch):
    hass = object()
    entry = SimpleNamespace(data={"host": "gateway.local", "port": 1502, "gateway_unit": 11})
    requests = []

    class ModbusError(Exception):
        pass

    class HomeAssistantError(Exception):
        pass

    async def read_holding_registers(start, count):
        requests.append(("read", start, count))
        if start == 50064:
            raise ModbusError("request timed out")
        return _profile(address=1)

    unit = SimpleNamespace(read_holding_registers=read_holding_registers)

    def async_get_unit(hass_arg, entry_arg, params, unit_id):
        requests.append(("acquire", hass_arg, entry_arg, params.host, params.port, unit_id))
        return unit

    monkeypatch.setitem(
        sys.modules,
        "homeassistant.components.modbus",
        SimpleNamespace(async_get_unit=async_get_unit),
    )
    monkeypatch.setitem(
        sys.modules, "homeassistant.exceptions", SimpleNamespace(HomeAssistantError=HomeAssistantError)
    )
    monkeypatch.setitem(
        sys.modules,
        "modbus_connection",
        SimpleNamespace(ModbusError=ModbusError, ModbusTcpParams=SimpleNamespace),
    )

    async def poll():
        managed_unit = get_etc_ii_unit(hass, entry)
        reading = await async_read_etc_ii(
            hass, entry.data, address=1, expected_model="multical_403", unit=managed_unit
        )
        assert reading.values["etc_energy_1"] == 123.5
        with pytest.raises(MBusError, match="request timed out"):
            await async_read_etc_ii(
                hass, entry.data, address=2, expected_model="multical_403", unit=managed_unit
            )

    asyncio.run(poll())
    assert requests == [
        ("acquire", hass, entry, "gateway.local", 1502, 11),
        ("read", 50000, 30),
        ("read", 50064, 30),
    ]
