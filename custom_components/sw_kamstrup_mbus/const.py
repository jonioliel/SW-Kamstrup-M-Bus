"""Constants for wired Kamstrup billing meters."""

DOMAIN = "sw_kamstrup_mbus"
SUBENTRY_METER = "meter"
DEFAULT_SCAN_INTERVAL = 300
DEFAULT_MULTIPLIER = 1.0
DEFAULT_MULTIPLIER_TARGET = "energy"
MULTIPLIER_TARGETS = (DEFAULT_MULTIPLIER_TARGET, "energy2")
BAUD_RATES = (300, 2400, 9600, 19200)
MODELS = {"multical_403": "MULTICAL 403", "multical_603": "MULTICAL 603"}

TRANSPORT_ETC_II = "etc_ii"
ETC_II_PORT = 502
ETC_II_UNIT = 99
ETC_II_MAX_ADDRESS = 240
COOLING_REGISTERS = ("unassigned", "energy1", "energy2")
ETC_II_REGISTER_FORMATS = ("auto", "fixed_point", "float32")
