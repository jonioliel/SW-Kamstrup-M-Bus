"""Exercise Kamstrup meter rosters and gateway settings without Home Assistant."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from openpyxl import Workbook

from custom_components.sw_kamstrup_mbus.config_model import (
    ConfigurationError,
    WorkbookError,
    endpoint_key,
    gateway_data,
    load_meter_workbook,
    meter_data,
)


class WorkbookTests(unittest.TestCase):
    def setUp(self):
        self.upload_path = Path(self.enterContext(TemporaryDirectory())) / "uploaded_file"

    def write_roster(self, headers, rows):
        workbook = Workbook()
        self.addCleanup(workbook.close)
        worksheet = workbook.active
        worksheet.append(headers)
        for row in rows:
            worksheet.append(row)
        workbook.save(self.upload_path)

    def test_extensionless_upload_preserves_identification_digits(self):
        self.write_roster(
            ("Name", "Primary address", "Model", "M-Bus ID"),
            [
                (" Plant room ", 0, "MULTICAL 403", "00123456"),
                ("North wing", 250, "multical_603", 654321),
                ("Workshop", 1, "403", None),
            ],
        )

        self.assertEqual(
            load_meter_workbook(self.upload_path),
            [
                {"name": "Plant room", "address": 0, "model": "multical_403", "mbus_id": "00123456"},
                {"name": "North wing", "address": 250, "model": "multical_603", "mbus_id": "00654321"},
                {"name": "Workshop", "address": 1, "model": "multical_403", "mbus_id": None},
            ],
        )

    def test_duplicate_primary_address_reports_workbook_row(self):
        self.write_roster(
            ("name", "address", "model"),
            [("Plant room", 12, "403"), ("North wing", "012", "603")],
        )

        with self.assertRaisesRegex(WorkbookError, "^duplicate_address:3$"):
            load_meter_workbook(self.upload_path)

    def test_invalid_model_reports_workbook_row(self):
        self.write_roster(
            ("name", "address", "model"),
            [("Plant room", 12, "403"), ("North wing", 13, "MULTICAL 999")],
        )

        with self.assertRaisesRegex(WorkbookError, "^invalid_row:3:model$"):
            load_meter_workbook(self.upload_path)


class ConfigModelTests(unittest.TestCase):
    def test_manual_meter_rejects_addresses_outside_primary_range(self):
        for address in (-1, 251, 255, 12.5, True):
            with self.subTest(address=address):
                with self.assertRaises(ConfigurationError) as raised:
                    meter_data({"name": "Meter", "address": address, "model": "403"})
                self.assertEqual(raised.exception.field, "address")

    def test_tcp_gateway_normalizes_ipv6_port_and_polling_default(self):
        title, data = gateway_data(
            {"name": " Gateway ", "transport": "tcp", "host": "[2001:0DB8:0::1]", "port": 4001.0}
        )

        self.assertEqual(title, "Gateway")
        self.assertEqual(
            data,
            {"transport": "tcp", "host": "2001:db8::1", "port": 4001, "scan_interval": 300},
        )
        self.assertEqual(endpoint_key(data), "tcp:[2001:db8::1]:4001")

    def test_tcp_gateway_normalizes_dns_name(self):
        _, data = gateway_data(
            {"name": "Gateway", "transport": "tcp", "host": " Meters.Example ", "port": "4001"}
        )

        self.assertEqual(endpoint_key(data), "tcp:[meters.example]:4001")

    def test_serial_gateway_rejects_polling_faster_than_five_minutes(self):
        settings = {
            "name": "Master",
            "transport": "serial",
            "serial_path": " /dev/serial/by-id/mbus-master ",
            "baudrate": "2400",
            "scan_interval": 300,
        }
        _, data = gateway_data(settings)
        self.assertEqual(data["baudrate"], 2400)
        self.assertEqual(data["scan_interval"], 300)
        self.assertEqual(endpoint_key(data), "serial:/dev/serial/by-id/mbus-master")

        with self.assertRaises(ConfigurationError) as raised:
            gateway_data({**settings, "scan_interval": 299})
        self.assertEqual(raised.exception.field, "scan_interval")
