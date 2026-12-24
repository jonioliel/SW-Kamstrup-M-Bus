"""Check Kamstrup's documented DIF and VIF variants without Home Assistant."""

import pytest

from custom_components.sw_kamstrup_mbus import decoder


def telegram(records, *, version=0x34, medium=0x0D, status=0, header=None):
    if isinstance(records, str):
        records = bytes.fromhex(records)
    if header is None:
        header = bytes.fromhex("70 02 00 71 2d 2c")
    payload = bytes.fromhex("08 01 72") + header
    payload += bytes((version, medium, 1, status, 0, 0)) + records
    return bytes((0x68, len(payload), len(payload), 0x68)) + payload + bytes((sum(payload) & 255, 0x16))


def test_documented_yearly_target_profile_combined_meter():
    # Kamstrup 55121890 §4.1, with an example current E3 value in the
    # document's placeholder and a different configurable M-Bus ID and serial.
    response = telegram(
        "04 06 86 20 00 00 "
        "04 86 ff 02 40 0d 03 00 "
        "04 ff 07 7f 76 00 00 04 ff 08 ca 25 00 00 "
        "04 13 23 7e 00 00 84 40 14 34 04 01 00 84 80 40 14 15 11 02 00 "
        "04 22 28 05 00 00 34 22 cd 05 00 00 "
        "02 59 bd 22 02 5d ae 01 02 61 0f 21 "
        "04 2d 12 01 00 00 14 2d ab 02 00 00 "
        "04 3b 59 01 00 00 14 3b 6a 01 00 00 "
        "04 ff 22 00 01 00 00 04 6d 17 2c 15 26 "
        "44 06 86 20 00 00 44 86 ff 02 d1 12 02 00 "
        "44 ff 07 00 00 00 00 44 ff 08 00 00 00 00 "
        "44 13 23 7e 00 00 c4 40 14 18 04 01 00 c4 80 40 14 33 10 02 00 "
        "54 2d 05 fe 01 00 54 3b 34 22 00 00 42 6c 15 26 "
        "02 ff 1a 02 1a 0c 78 09 03 00 71 "
        "04 ff 16 e5 84 1e 00 04 ff 17 31 d4 b4 00",
        status=0x10,
    )
    reading = decoder.decode_meter((response,), expected_model="multical_403", expected_mbus_id="71000270")
    assert reading.mbus_id == "71000270"
    assert reading.serial_number == "71000309"
    assert reading.model == "multical_403"
    assert reading.medium == 0x0D
    assert reading.status == 0x10
    assert reading.values == pytest.approx({
        "heating_energy": 8326,
        "cooling_energy": 200000,
        "volume": 32.291,
        "operating_hours": 1320,
        "error_hours": 1485,
        "flow_temperature": 88.93,
        "return_temperature": 4.30,
        "temperature_difference": 84.63,
        "thermal_power": 27.4,
        "volume_flow": 0.345,
        "info_code": 256,
    })


@pytest.mark.parametrize(("medium", "energy_key"), [
    (0x0A, "cooling_energy"), (0x0B, "cooling_energy"),
    (0x04, "heating_energy"), (0x0C, "heating_energy"),
])
def test_medium_identifies_unqualified_counter(medium, energy_key):
    reading = decoder.decode_meter(
        (telegram("0c 05 89 67 45 23", medium=medium),), expected_model="multical_403"
    )
    assert reading.values == pytest.approx({energy_key: 2345678.9})
    assert reading.serial_number is None


@pytest.mark.parametrize(("energy_vib", "energy"), [
    ("85 3c", 3.6), ("8e 3c", 10), ("fb 80 ff 02", 3600),
    ("fb 88 3c", 1000), ("fb 8c 3c", 4.1868),
])
def test_combined_cooling_qualifiers_and_energy_unit_scaling(energy_vib, energy):
    reading = decoder.decode_meter(
        (telegram(f"04 06 05 00 00 00 04 {energy_vib} 24 00 00 00", version=0x35),),
        expected_model="multical_603",
    )
    assert reading.values == pytest.approx({"heating_energy": 5, "cooling_energy": energy})


def test_signed_measurements_and_tagged_analog_inputs():
    reading = decoder.decode_meter((telegram(
        "04 2d ee ff ff ff 02 61 18 fc "
        "02 e9 ff 1e 08 01 04 e8 ff 1f 76 0b 00 00 "
        "02 e5 ff 1e 04 01 "  # P1 temperature, not pressure
        "02 d9 ff 0b b9 00 02 dd ff 0c e8 03 "
        "04 93 ff 09 44 01 00 00 04 bb ff 0d 65 01 00 00",
        version=0x3D, medium=0x0A,
    ),), expected_model="multical_603")
    assert reading.values == pytest.approx({
        "thermal_power": -1.8, "temperature_difference": -10,
        "pressure_1": 2.64, "pressure_2": 2.934, "temperature_3": 1.85,
        "temperature_4": 10, "volume_2": 0.324, "volume_flow_2": 0.357,
    })


def test_target_maxima_tariffs_pulses_and_record_errors_are_never_live_values():
    reading = decoder.decode_meter((telegram(
        "44 06 01 00 00 00 "  # Storage 1
        "84 01 06 01 00 00 00 "  # Storage 2
        "84 10 06 01 00 00 00 "  # Tariff 1 (Kamstrup TA2)
        "84 80 10 06 01 00 00 00 "  # Tariff 4
        "84 80 40 06 01 00 00 00 "  # Pulse subunit 2
        "34 06 01 00 00 00 "  # Value during error state
        "14 2d ab 02 00 00 24 3b 23 00 00 00 "  # Maximum and minimum
        "04 86 15 00 00 00 00 "  # Unrecognized qualifier
        "04 13 ff ff ff ff", medium=0x0A,
    ),), expected_model="multical_403")
    assert reading.values == {}


def test_603_combined_energy_ambiguity_and_module_based_mapping():
    ambiguous = telegram("04 06 05 00 00 00 02 59 bd 22", version=0x35, medium=0x0D)
    recognized = telegram("04 06 05 00 00 00 04 ff 16 e5 84 1e 00", version=0x35, medium=0x0D)
    conflicting = telegram("04 06 05 00 00 00 04 06 ff ff ff ff 04 86 3c 12 00 00 00", version=0x35)
    assert decoder.decode_meter((ambiguous,), expected_model="multical_603").values == {"flow_temperature": 88.93}
    assert decoder.decode_meter((recognized,), expected_model="multical_603").values == {"heating_energy": 5}
    assert decoder.decode_meter((conflicting,), expected_model="multical_603").values == {"cooling_energy": 18}


def test_a_failed_qualified_cooling_counter_does_not_turn_plain_energy_into_cooling():
    frame = telegram("04 06 05 00 00 00 04 86 3c ff ff ff ff", version=0x35, medium=0x0A)
    assert decoder.decode_meter((frame,), expected_model="multical_603").values == {}


def test_record_boundary_continuations_and_status_bits():
    first = telegram("04 06 1f 00 00 00 2f 1f 83 ff", status=8)
    last = telegram("0d 78 02 5e 1f 04 86 3c 11 00 00 00 0f 1f", status=16)
    assert decoder.has_more_records(first)
    assert not decoder.has_more_records(last)
    reading = decoder.decode_meter((first, last), expected_model="multical_403")
    assert reading.status == 24
    assert reading.values == {"heating_energy": 31, "cooling_energy": 17}

    with pytest.raises(decoder.DecodeError, match="continuation"):
        decoder.decode_meter((first,), expected_model="multical_403")
    with pytest.raises(decoder.DecodeError, match="changed between frames"):
        decoder.decode_meter((first, telegram("", medium=0x0B)), expected_model="multical_403")


@pytest.mark.parametrize("raw_records", ["04 06 01 02", "04 86", "04 86 ff", "84", "04 fc fe"])
def test_checksummed_truncated_records_are_rejected(raw_records):
    frame = telegram(raw_records)
    with pytest.raises(decoder.DecodeError, match="Truncated"):
        decoder.has_more_records(frame)
    with pytest.raises(decoder.DecodeError, match="Truncated"):
        decoder.decode_meter((frame,), expected_model="multical_403")


def test_identity_and_frame_shape_are_checked():
    frame = telegram("04 06 00 00 00 00")
    reading = decoder.decode_meter((frame,), expected_model="multical_403")
    assert reading.values["heating_energy"] == 0
    for invalid in (frame[:-1], frame[:-2] + bytes((frame[-2] ^ 1, 0x16))):
        with pytest.raises(decoder.DecodeError, match="Invalid M-Bus long frame"):
            decoder.decode_meter((invalid,), expected_model="multical_403")
    with pytest.raises(decoder.DecodeError, match="another meter model"):
        decoder.decode_meter((frame,), expected_model="multical_603")
    with pytest.raises(decoder.DecodeError, match="unexpected meter ID"):
        decoder.decode_meter((frame,), expected_model="multical_403", expected_mbus_id="11111111")
    with pytest.raises(decoder.DecodeError, match="unexpected meter ID"):
        decoder.decode_meter(
            (telegram("", header=bytes.fromhex("ff 02 00 71 2d 2c")),), expected_model="multical_403"
        )


def test_meter_multiplier_adjusts_energy_after_decoding():
    reading = decoder.MeterReading(
        mbus_id="00001234", serial_number="12345", model="multical_603",
        medium=0x0D, status=0, register_format="fixed_point",
        values={
            "cooling_energy": 100.0, "heating_energy": 4.0,
            "etc_energy_1": 4.0, "etc_energy_2": 100.0, "thermal_power": -2.0,
            "volume": 80.0, "volume_flow": 0.7, "flow_temperature": 8.5,
        },
    )
    adjusted = reading.with_multiplier(2.5)
    assert adjusted.values == {
        "cooling_energy": 250.0, "heating_energy": 10.0,
        "etc_energy_1": 10.0, "etc_energy_2": 250.0, "thermal_power": -2.0,
        "volume": 80.0, "volume_flow": 0.7, "flow_temperature": 8.5,
    }
    assert reading.values["cooling_energy"] == 100.0
    assert adjusted.mbus_id == reading.mbus_id
    assert adjusted.register_format == "fixed_point"
    assert reading.with_multiplier(1.0) is reading


def test_meter_multiplier_preserves_missing_values_and_omits_overflow():
    reading = decoder.MeterReading(
        mbus_id=None, serial_number=None, model="multical_403", medium=None, status=None,
        values={"cooling_energy": 1e10, "flow_temperature": 8.0},
    )
    adjusted = reading.with_multiplier(1e300)
    assert adjusted.values == {"flow_temperature": 8.0}



@pytest.mark.parametrize("cooling_register, expected_cooling", [("energy2", 321.0), ("energy1", 12.3)])
def test_energy2_multiplier_scales_only_its_counter_and_mapped_cooling(cooling_register, expected_cooling):
    reading = decoder.MeterReading(
        mbus_id=None, serial_number=None, model="multical_603", medium=None, status=None,
        values={
            "etc_energy_1": 12.3, "etc_energy_2": 32.1,
            "cooling_energy": 32.1 if cooling_register == "energy2" else 12.3,
            "thermal_power": -0.7,
        },
    )
    adjusted = reading.with_multiplier(10, "energy2", cooling_register=cooling_register)
    assert adjusted.values == {
        "etc_energy_1": 12.3, "etc_energy_2": 321.0,
        "cooling_energy": expected_cooling, "thermal_power": -0.7,
    }
