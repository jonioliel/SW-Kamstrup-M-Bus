"""Exercise Kamstrup meter rosters and gateway settings without Home Assistant."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from openpyxl import Workbook

from custom_components.sw_kamstrup_mbus.config_model import (
    ConfigurationError,
    WorkbookError,
    WorkbookIssue,
    endpoint_key,
    gateway_data,
    list_meter_worksheets,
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

        result = load_meter_workbook(self.upload_path)
        self.assertEqual(result.issues, [])
        self.assertEqual(
            [record.data for record in result.meters],
            [
                {"name": "Plant room", "address": 0, "model": "multical_403",
                 "mbus_id": "00123456", "multiplier": 1.0, "multiplier_target": "energy"},
                {"name": "North wing", "address": 250, "model": "multical_603",
                 "mbus_id": "00654321", "multiplier": 1.0, "multiplier_target": "energy"},
                {"name": "Workshop", "address": 1, "model": "multical_403",
                 "mbus_id": None, "multiplier": 1.0, "multiplier_target": "energy"},
            ],
        )
        self.assertFalse(any(record.multiplier_provided for record in result.meters))

    def test_workbook_multiplier_distinguishes_blanks_from_explicit_values(self):
        self.write_roster(
            ("Name", "Address", "Model", "Multiplier"),
            [
                ("Fractional factor", 12, "403", 1.025),
                ("Explicit default", 13, "603", 1),
                ("Blank cell", 14, "403", None),
                ("Whitespace", 15, "403", "   "),
            ],
        )

        result = load_meter_workbook(self.upload_path)

        self.assertEqual(result.issues, [])
        self.assertEqual(
            [
                (record.data["multiplier"], record.data["multiplier_target"], record.multiplier_provided)
                for record in result.meters
            ],
            [(1.025, "energy", True), (1.0, "energy", True), (1.0, "energy", False), (1.0, "energy", False)],
        )

    def test_workbook_energy_two_notes_preserve_target_and_explicit_default(self):
        self.write_roster(
            ("Name", "Address", "Model", "מכפיל"),
            [
                ("Energy Two", 12, "603", "אנרגייה 2 פי 10"),
                ("No change in scale", 13, "603", "אנרגייה 2 ללא מכפיל"),
                ("Fractional factor", 14, "603", "\u200fאנרגיה  2 פי 0.25"),
                ("Invalid factor", 15, "603", "אנרגייה 2 פי 0"),
                ("Unknown target", 16, "603", "אנרגייה 3 פי 10"),
            ],
        )

        result = load_meter_workbook(self.upload_path)

        self.assertEqual(
            [
                (record.row, record.data["multiplier"], record.data["multiplier_target"], record.multiplier_provided)
                for record in result.meters
            ],
            [(2, 10.0, "energy2", True), (3, 1.0, "energy2", True), (4, 0.25, "energy2", True)],
        )
        self.assertEqual(
            result.issues,
            [WorkbookIssue("Sheet", row, "invalid_row", "multiplier") for row in (5, 6)],
        )

    def test_invalid_workbook_multiplier_reports_its_row(self):
        self.write_roster(
            ("Name", "Address", "Model", "Multiplier"),
            [
                ("Wrong type", 12, "403", True),
                ("Wrong scale", 13, "403", 0),
                ("Wrong text", 14, "603", "N/A"),
                ("Valid factor", 15, "603", 2.5),
            ],
        )

        result = load_meter_workbook(self.upload_path)

        self.assertEqual(
            [(record.row, record.data["multiplier"]) for record in result.meters], [(5, 2.5)]
        )
        self.assertEqual(
            result.issues,
            [WorkbookIssue("Sheet", row, "invalid_row", "multiplier") for row in (2, 3, 4)],
        )

    def test_combined_rosters_skip_electricity_and_use_hebrew_hvac_headers(self):
        workbook = Workbook()
        self.addCleanup(workbook.close)
        electricity = workbook.active
        electricity.title = "חשמל"
        electricity.append(("ADD", "S/N", "שם"))
        electricity.append((12, 12345678, "Power meter"))
        hvac = workbook.create_sheet('מ"א')
        hvac.append(("Gateway", "Subnet Mask", "כתובת IP"))
        hvac.append(("192.0.2.1", "255.255.255.0", "192.0.2.100"))
        hvac.append((None,))
        hvac.append(("כתובת", "מספר מונה (S/N)", "סוג מונה\n(Type)", "מיקום וקומה", "שם דייר", "מכפיל"))
        hvac.append((12, 87654321, "603С619", "Floor 1", "Cooling 1", 0.75))
        hvac.append((13, 87654322, "403TH0619", "Floor 2", "Cooling 2"))
        hvac.append((14, 87654323, None, "Floor 3", "Unknown model"))
        hvac.append((None, None, None, "Notes for the installer"))
        other = workbook.create_sheet("Other gateway")
        other.append(("Name", "Address", "Model"))
        other.append(("Cooling 3", 12, "603"))
        workbook.save(self.upload_path)

        result = load_meter_workbook(self.upload_path)

        # The serial number is not the configurable M-Bus header ID.
        self.assertEqual(
            [(record.sheet, record.row, record.data) for record in result.meters],
            [
                ('מ"א', 5, {"name": "Cooling 1", "address": 12, "model": "multical_603",
                           "mbus_id": None, "multiplier": 0.75, "multiplier_target": "energy"}),
                ('מ"א', 6, {"name": "Cooling 2", "address": 13, "model": "multical_403",
                           "mbus_id": None, "multiplier": 1.0, "multiplier_target": "energy"}),
                ("Other gateway", 2, {"name": "Cooling 3", "address": 12, "model": "multical_603",
                                        "mbus_id": None, "multiplier": 1.0, "multiplier_target": "energy"}),
            ],
        )
        self.assertEqual(result.issues, [WorkbookIssue('מ"א', 7, "invalid_row", "model")])

    def test_selected_worksheet_does_not_parse_unrelated_rows(self):
        workbook = Workbook()
        self.addCleanup(workbook.close)
        workbook.active.title = "Electricity"
        workbook.active.append(("Name", "ADD", "S/N"))

        north = workbook.create_sheet("North gateway")
        north.append(("Name", "Address", "Model"))
        north.append(("North wing", 12, "403"))
        north.append(("Missing model", 13, None))

        south = workbook.create_sheet("South gateway")
        south.append(("Name", "Address", "Model"))
        south.append(("South wing", 12, "603"))
        south.cell(row=4097, column=1, value="Beyond the roster limit")
        workbook.save(self.upload_path)

        upload = self.upload_path.read_bytes()
        self.assertEqual(
            list_meter_worksheets(upload), ["Electricity", "North gateway", "South gateway"]
        )
        result = load_meter_workbook(upload, sheet_name="North gateway")
        self.assertEqual(
            [(record.data["name"], record.sheet, record.row) for record in result.meters],
            [("North wing", "North gateway", 2)],
        )
        self.assertEqual(
            result.issues, [WorkbookIssue("North gateway", 3, "invalid_row", "model")]
        )

        for sheet_name, code in (
            ("Electricity", "invalid_headers"),
            ("South gateway", "file_too_large"),
            ("Missing worksheet", "invalid_sheet"),
        ):
            with self.subTest(sheet_name=sheet_name):
                with self.assertRaisesRegex(WorkbookError, f"^{code}$"):
                    load_meter_workbook(upload, sheet_name=sheet_name)

    def test_duplicate_primary_address_preserves_both_workbook_rows(self):
        self.write_roster(
            ("name", "address", "model"),
            [("Plant room", 12, "403"), ("North wing", "012", "603")],
        )

        result = load_meter_workbook(self.upload_path)

        self.assertEqual([(record.row, record.data["address"]) for record in result.meters], [(2, 12), (3, 12)])
        self.assertEqual(result.issues, [])

    def test_invalid_model_reports_workbook_row(self):
        self.write_roster(
            ("name", "address", "model"),
            [("Plant room", 12, "403"), ("North wing", 13, "MULTICAL 999")],
        )

        result = load_meter_workbook(self.upload_path)

        self.assertEqual([record.row for record in result.meters], [2])
        self.assertEqual(result.issues, [WorkbookIssue("Sheet", 3, "invalid_row", "model")])

    def test_diagnoses_all_invalid_rows_and_duplicate_columns(self):
        workbook = Workbook()
        self.addCleanup(workbook.close)
        workbook.active.append(("name", "address", "primary address", "model"))
        second = workbook.create_sheet("Roster")
        second.append(("name", "address", "model"))
        second.append(("Invalid", 251, "403"))
        second.append(("Invalid", 12, "603-electricity"))
        workbook.save(self.upload_path)

        result = load_meter_workbook(self.upload_path)

        self.assertEqual(result.meters, [])
        self.assertEqual(
            result.issues,
            [
                WorkbookIssue("Sheet", 1, "invalid_headers", "address"),
                WorkbookIssue("Roster", 2, "invalid_row", "address"),
                WorkbookIssue("Roster", 3, "invalid_row", "model"),
            ],
        )

    def test_distinguishes_unrelated_workbook_from_empty_roster(self):
        for headers, code in ((("name", "ADD", "S/N"), "invalid_headers"), (("name", "address", "model"), "no_rows")):
            with self.subTest(headers=headers):
                self.write_roster(headers, [])
                with self.assertRaisesRegex(WorkbookError, f"^{code}$"):
                    load_meter_workbook(self.upload_path)


class ConfigModelTests(unittest.TestCase):
    def test_manual_meter_rejects_addresses_outside_primary_range(self):
        for address in (-1, 251, 255, 12.5, True):
            with self.subTest(address=address):
                with self.assertRaises(ConfigurationError) as raised:
                    meter_data({"name": "Meter", "address": address, "model": "403"})
                self.assertEqual(raised.exception.field, "address")

    def test_manual_meter_accepts_positive_numeric_multiplier(self):
        meter = {"name": "Meter", "address": 12, "model": "403"}
        self.assertEqual(meter_data(meter)["multiplier"], 1.0)
        for value, expected in ((None, 1.0), ("", 1.0), (2, 2.0), (" 0.125 ", 0.125)):
            with self.subTest(value=value):
                result = meter_data({**meter, "multiplier": value})["multiplier"]
                self.assertIsInstance(result, float)
                self.assertEqual(result, expected)

    def test_manual_meter_rejects_invalid_multiplier(self):
        meter = {"name": "Meter", "address": 12, "model": "403"}
        for value in (False, True, 0, -0.25, "invalid", "NaN", float("inf"), "-inf", "1e309"):
            with self.subTest(value=value):
                with self.assertRaises(ConfigurationError) as raised:
                    meter_data({**meter, "multiplier": value})
                self.assertEqual(raised.exception.field, "multiplier")
                self.assertEqual(raised.exception.code, "invalid_multiplier")

    def test_manual_meter_validates_multiplier_target(self):
        meter = {"name": "Meter", "address": 12, "model": "603", "multiplier": "10"}
        self.assertEqual(meter_data(meter)["multiplier_target"], "energy")
        self.assertEqual(meter_data({**meter, "multiplier_target": "energy2"})["multiplier_target"], "energy2")
        with self.assertRaises(ConfigurationError) as raised:
            meter_data({**meter, "multiplier_target": "flow"})
        self.assertEqual(raised.exception.field, "multiplier_target")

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

    def test_etc_ii_gateway_defaults_and_shares_tcp_endpoint_identity(self):
        title, settings = gateway_data({
            "name": " Cooling gateway ", "transport": "etc_ii", "host": "Meters.Example.",
        })
        self.assertEqual(title, "Cooling gateway")
        self.assertEqual(settings, {
            "transport": "etc_ii", "host": "meters.example", "port": 502,
            "gateway_unit": 99, "cooling_register": "unassigned", "scan_interval": 300,
            "register_format": "auto",
        })

        _, raw_tcp = gateway_data({
            "name": "Raw gateway", "transport": "tcp", "host": "meters.example", "port": "502",
        })
        self.assertEqual(endpoint_key(settings), endpoint_key(raw_tcp))

    def test_etc_ii_gateway_validates_explicit_mapping_and_address(self):
        settings = {
            "name": "Gateway", "transport": "etc_ii", "host": "meters.example", "port": "1502",
            "gateway_unit": "247", "cooling_register": "energy2",
        }
        _, data = gateway_data(settings)
        self.assertEqual(data["port"], 1502)
        self.assertEqual(data["gateway_unit"], 247)
        self.assertEqual(data["cooling_register"], "energy2")

        for field, value in (
            ("gateway_unit", 0), ("gateway_unit", 248), ("cooling_register", "energy3"), ("port", ""),
        ):
            with self.subTest(field=field, value=value):
                with self.assertRaises(ConfigurationError) as raised:
                    gateway_data({**settings, field: value})
                self.assertEqual(raised.exception.field, field)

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
