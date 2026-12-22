# SW Kamstrup M-Bus

SW Kamstrup M-Bus reads MULTICAL 403 and MULTICAL 603 meters equipped for wired M-Bus and adds them as devices in Home Assistant. Connect Home Assistant to a transparent TCP M-Bus gateway or a local serial M-Bus master. Set the master and meters to the same baud rate. Local serial uses 8 data bits, even parity and 1 stop bit (8E1).

The 403 needs a compatible wired M-Bus module. The 603 can use the integrated wired interface or a compatible module, depending on its version. A wired master supplies the M-Bus physical connection. The TCP setting expects a raw M-Bus stream. See the [Kamstrup wired module and meter protocol](https://kamstrup-delivery.sitecorecontenthub.cloud/api/public/content/62438-downloadOriginal?v=9d747cba#page=15).

## Installation

Use Home Assistant Core 2026.11 or later.

1. Go to **Settings → Marketplace → Add from link** and enter `https://github.com/jonioliel/SW-Kamstrup-M-Bus`. If you use HACS, add the same URL as a custom repository of type **Integration**.
2. Install **SW Kamstrup M-Bus** and restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration → SW Kamstrup M-Bus**. Enter the TCP gateway host and port or the local serial master's device path and baud rate.

For manual installation, copy the [sw_kamstrup_mbus](custom_components/sw_kamstrup_mbus/) folder from a source checkout into `/config/custom_components/`, or extract an installation ZIP built below into the Home Assistant configuration directory, usually `/config`. Restart Home Assistant and add the integration as in step 3.

## Add meters

From the Kamstrup gateway entry, add a meter using its name, primary M-Bus address (0–250) and model. If you know the meter’s M-Bus identification number, enter it so the integration can check which meter responds at that address.

To add multiple meters, open the gateway’s options and upload an `.xlsx` workbook. Review the preview and confirm the meters to add. The preview skips addresses already on this gateway.

Put one meter on each row of the first worksheet and use the columns `name`, `address` and `model`. An optional `mbus_id` column holds the M-Bus identification number. Format identification numbers with leading zeroes as Excel text.

| name | address | model | mbus_id |
| --- | --- | --- | --- |
| Plant room | 12 | MULTICAL 403 | 00123456 |
| North wing | 13 | MULTICAL 603 | |

## Measurements and polling

Each meter has its own device, with its configured address and model and its reported M-Bus identifier. If the telegram includes the physical serial number, the device displays it. The address can be edited without replacing existing entity identifiers.

| Measurement | Home Assistant unit |
| --- | --- |
| Cooling energy E3, and heating energy E1 when present | kWh |
| Signed thermal power | kW |
| Water volume and flow | m³ and m³/h |
| Supply and return temperatures and their difference | °C and K |
| Operating and error hours, info code, optional pressure and additional probe values | Depends on the telegram |

The cooling counter is the primary consumption sensor. Home Assistant can record long-term statistics for it using the cumulative counter. A cooling-only telegram can carry the cooling counter as an ordinary energy record. A combined telegram must identify cooling explicitly or establish the meaning of its current E3 record. If the meter does not report usable cooling energy, that sensor remains unavailable. The supported fields depend on the meter and its configured datagram. [Wired M-Bus records](https://kamstrup-delivery.sitecorecontenthub.cloud/api/public/content/62438-downloadOriginal?v=9d747cba#page=15) · [Kamstrup datagram profiles](https://kamstrup-delivery.sitecorecontenthub.cloud/api/public/content/59525-downloadOriginal?v=c57440b5#page=4)

The master polls one configured address at a time. Its default and minimum interval are 300 seconds. Each request reads the meter's current telegram, including all the quantities in that telegram. The integration does not change meter settings. The diagnostic sensor exposes `primary_address`, `mbus_id`, `mbus_status`, `last_successful_read` and `cooling_reported`. The last successful read timestamp advances when values stay unchanged.

For an ARX connection, use the meter's registered Home Assistant entity IDs and verify each state’s unit. Compute period consumption from the difference between verified cumulative readings. Preserve unavailable states as missing data. Confirm the continuity of the counter before comparing readings across a meter replacement or reset.

## Pilot verification

Start with one physical meter. Verify its address and identification against the master or meter configuration. Compare its reported readings and units with the meter display, then check that readings continue to update on subsequent polls. Repeat with a local serial master and a transparent TCP gateway if you intend to use both.

If the meter responds and the diagnostic reports `cooling_reported: false`, inspect the meter application and the configured telegram for E3. Heating and archived readings have different meanings from current cooling consumption.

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
