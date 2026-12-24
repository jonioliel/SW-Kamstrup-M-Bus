# SW Kamstrup M-Bus

SW Kamstrup M-Bus reads MULTICAL 403 and MULTICAL 603 meters equipped for wired M-Bus and adds them as devices in Home Assistant. Connect Home Assistant to a raw M-Bus TCP gateway, a local serial M-Bus master, or a SATEC ETC II gateway configured for M-Bus. Set the master and meters to the same baud rate. Local serial uses 8 data bits, even parity and 1 stop bit (8E1).

The 403 needs a compatible wired M-Bus module. The 603 can use the integrated wired interface or a compatible module, depending on its version. A wired master supplies the M-Bus physical connection. The **Raw M-Bus TCP gateway** option expects a transparent M-Bus byte stream. See the [Kamstrup wired module and meter protocol](https://kamstrup-delivery.sitecorecontenthub.cloud/api/public/content/62438-downloadOriginal?v=9d747cba#page=15).

## Installation

Use Home Assistant Core 2026.11 or later.

1. Go to **Settings → Marketplace → Add from link** and enter `https://github.com/jonioliel/SW-Kamstrup-M-Bus`. If you use HACS, add the same URL as a custom repository of type **Integration**.
2. Install **SW Kamstrup M-Bus** and restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration → SW Kamstrup M-Bus**. Choose **Raw M-Bus TCP gateway**, **SATEC ETC II gateway (Modbus/TCP)**, or **USB or serial master** and enter its connection settings.
4. Choose **Add a meter manually**, **Import meters from Excel**, or **Save the gateway and add meters later**. Confirm the manual form or Excel preview to save the gateway and its initial meters together.

For manual installation, copy the [sw_kamstrup_mbus](custom_components/sw_kamstrup_mbus/) folder from a source checkout into `/config/custom_components/`, or extract an installation ZIP built below into the Home Assistant configuration directory, usually `/config`. Restart Home Assistant and add the integration as in step 3.

To change an existing gateway’s connection or polling interval, use the gateway entry’s **⋮ → Reconfigure** action.

## SATEC ETC II over Modbus/TCP

Enter the gateway host, its Modbus/TCP port (default 502), and the gateway’s own Modbus unit ID (default 99). Enter each meter’s primary M-Bus address in its meter form. ETC II supports primary addresses 1–240. The ETC II needs the factory M-Bus option and an external RS-485 to M-Bus converter on COM4. [SATEC ETC II installation manual, Appendix A](https://www.satec-global.com/wp-content/uploads/2023/03/ETC-II-Manual.pdf#page=55)

To switch an existing TCP gateway, open **⋮ → Reconfigure** and choose **SATEC ETC II gateway (Modbus/TCP)**. Saving the new connection keeps its configured meters.

**Register format** defaults to **Auto**, including on existing gateways. Auto uses the measurement register contents to recognize fixed-point integers or 32-bit IEEE 754 floating-point values. If you know the format your ETC II firmware returns, open **⋮ → Reconfigure** and select **Fixed-point integer** or **IEEE 754 float (32-bit)** to choose it explicitly.

The fixed-point format uses the precision in the ETC II register profile to convert counts to measurements. IEEE 754 registers already carry values in the profile’s units. Both formats report thermal power in kW in Home Assistant. [SATEC ETC II register profile](https://www.satec-global.com/wp-content/uploads/2023/03/ETC-II-Manual.pdf#page=56) · [SATEC ETC II Modbus data formats](https://www.satec-global.com/wp-content/uploads/2025/09/ETC-II-Modbus.pdf#page=6)

| Measurement | Fixed-point count | Home Assistant unit |
| --- | --- | --- |
| Energy 1 and Energy 2 | 0.1 kWh | kWh |
| Thermal power | 10 W | kW |
| Water volume | 0.1 m³ | m³ |
| Water flow | 0.1 m³/h | m³/h |
| Supply and return temperatures | 0.1 °C | °C |
| Temperature difference | 0.1 K | K |

The **ETC II energy 1** and **ETC II energy 2** sensors report the gateway’s two generic counters in kWh. Leave **Cooling counter** unassigned until you verify which counter matches the meter’s cooling reading, then select **Energy 1** or **Energy 2**.

Correcting the register format can change the cumulative reading shown in Home Assistant. Compare the corrected value and unit with the meter display. Use the first verified corrected reading as the baseline for future consumption calculations. A jump between an older reading and the corrected reading can reflect the change in format.

For ETC II, check the meter’s **M-Bus poll status** sensor. Its `etc_ii_register_format` attribute shows the decoding format. When an ETC II read fails, `etc_ii_error` gives the reason and `etc_ii_address_words` shows the two raw address words when available. A register block with a missing or mismatched primary address leaves the meter’s measurement sensors unavailable. Compare the configured primary address with the gateway’s meter list.

## Add meters

For an existing gateway, open its options in **Settings → Devices & services → SW Kamstrup M-Bus**. Choose **Add meter manually** or **Import Excel**. The integration page also supports the Home Assistant **Add meter** action.

For manual setup, enter a name, the primary M-Bus address (0–250 for raw M-Bus or 1–240 for ETC II), and the MULTICAL model. If you know the M-Bus ID in the telegram header, you can also enter it to verify the meter identity. Set **Meter multiplier** to scale cumulative energy readings. Leave it blank to use 1. Under **Energy counters to scale**, choose **All energy counters** or **ETC II Energy 2 only**. A meter can be added before it responds to polling.

Upload an `.xlsx` workbook and choose the worksheet that contains the meter list. Use columns for the name, primary M-Bus address, and model. The importer recognizes Hebrew and English headings. The preview contains rows from the selected worksheet and shows each meter’s source row. Rows with missing or unsupported data are listed for review. When several rows share an address, select the row that matches the meter. Review the selection and confirm before saving. To import a different worksheet, start another import.

To update a configured meter, use a row with the same primary address and model. If the row includes an M-Bus ID, it must match the configured ID. Select each change you want to apply in the preview. Confirming it saves the factor and which energy counters it applies to. A blank multiplier cell leaves both settings in place.

The optional `mbus_id` column holds the M-Bus telegram identifier. Keep leading zeroes by formatting the cell as text. A physical serial-number column is not used as the M-Bus ID.

The optional `multiplier` column (Hebrew `מכפיל`) accepts positive numbers, including decimals. A plain number applies to all cumulative energy counters. A missing column or blank cell uses 1 for a new meter. To change a multiplier or its target individually, edit the meter in Home Assistant.

| name | address | model | mbus_id | multiplier |
| --- | --- | --- | --- | --- |
| Plant room | 12 | MULTICAL 403 | 00123456 | 2.5 |
| North wing | 13 | MULTICAL 603 | | |

For installations using ETC II Energy 2, the notes in the table also work as cell values.

| Multiplier cell | Factor | Energy counters to scale |
| --- | --- | --- |
| `2.5` | 2.5 | All energy counters |
| `אנרגייה 2 פי 10` | 10 | ETC II Energy 2 only |
| `אנרגייה 2 ללא מכפיל` or `אנרגייה 2 בלי מכפיל` | 1 | ETC II Energy 2 only |

## Measurements and polling

Each meter has its own device, with its configured address and model and its reported M-Bus identifier. With raw M-Bus, the device displays the physical serial number when the telegram includes it. The address can be edited without replacing existing entity identifiers.

Measurements available through raw M-Bus depend on the meter and its datagram.

| Measurement | Home Assistant unit |
| --- | --- |
| Cooling energy E3, and heating energy E1 when present | kWh |
| Signed thermal power | kW |
| Water volume and flow | m³ and m³/h |
| Supply and return temperatures and their difference | °C and K |
| Operating and error hours, info code, optional pressure and additional probe values | Depends on the telegram |

The meter multiplier applies after the selected energy counters are decoded to kWh. If the target is **ETC II Energy 2 only**, it also applies to the cooling energy sensor when the gateway’s **Cooling counter** is set to **Energy 2**. Check the effective `multiplier` and `multiplier_target` in the meter’s **M-Bus poll status** diagnostic.

The cooling counter is the primary consumption sensor. Home Assistant can record long-term statistics for it using the cumulative counter. A cooling-only telegram can carry the cooling counter as an ordinary energy record. A combined telegram must identify cooling explicitly or establish the meaning of its current E3 record. If the meter does not report usable cooling energy, that sensor remains unavailable. [Wired M-Bus records](https://kamstrup-delivery.sitecorecontenthub.cloud/api/public/content/62438-downloadOriginal?v=9d747cba#page=15) · [Kamstrup datagram profiles](https://kamstrup-delivery.sitecorecontenthub.cloud/api/public/content/59525-downloadOriginal?v=c57440b5#page=4)

The master polls one configured address at a time. Its default and minimum interval are 300 seconds. Raw M-Bus reads the meter’s current telegram. ETC II mode reads the gateway’s Modbus registers. The integration does not change meter settings. For raw M-Bus, the diagnostic sensor exposes `primary_address`, `mbus_id`, `mbus_status`, `last_successful_read` and `cooling_reported`. The last successful read timestamp advances when values stay unchanged.

ARX can read cumulative energy in kWh directly from the meter’s registered Home Assistant entities. Home Assistant has already applied the configured multiplier to the selected energy counters. Compute period consumption from the difference between verified readings of the same counter under the same settings. After changing a multiplier or its target, use the first verified reading under the new settings as the baseline for future consumption. Preserve unavailable states as missing data and check counter continuity after a meter replacement or reset.

## Pilot verification

Start with one physical meter. Verify its address and identification against the master or meter configuration. Select **Test M-Bus reading before saving** in the manual meter form to check the configured address and meter identity. Compare its reported values and units with the meter display. For an energy counter selected for scaling, multiply the display reading by the configured factor before comparing. Check that readings continue to update on subsequent polls. Repeat on each connection type you plan to use.

Over raw M-Bus TCP, if the connection opens and the log reports a timeout waiting for the SND_NKE acknowledgment, polling stopped at link initialization before requesting a meter reading.

For raw M-Bus, if the meter responds and the diagnostic reports `cooling_reported: false`, inspect the meter application and the configured telegram for E3. Heating and archived readings have different meanings from current cooling consumption.

## Build an installation ZIP

Run this command from the repository root.

```sh
python build_package.py
```

The script writes `dist/sw_kamstrup_mbus-<version>.zip` using the version from the integration manifest. The ZIP contains only `custom_components/sw_kamstrup_mbus/` and its files.

## Tests

Run the decoder, transport and configuration tests locally with Python 3.12 or later.

```sh
python -m pip install pytest defusedxml==0.7.1 openpyxl==3.1.5 pyserial==3.5
python -m pytest -q
```
