"""
Local configuration for the statusboard.

Copy this file to `local_settings.py` and adjust the values for your setup.
The real file is ignored by git so your private data stays local.
"""

# Timezone used for the board (run `timedatectl list-timezones` for options).
TZ = "Europe/Berlin"

# Unrelated example coordinates. Replace these only in local_settings.py.
LAT = 51.05
LON = 13.74

# Optional driving estimates. Each label maps to a baseline drive in minutes.
# COMMUTES = {"Office": {"minutes": 25, "destination": (51.10, 13.65)}}
COMMUTES = {}
# For live traffic, run python3 configure_traffic.py on the Pi. The key file
# takes precedence over this optional setting. Without either, ETAs are offline.
TOMTOM_API_KEY = ""

# Optional RMV departures. Enter up to three public stop names and the minimum
# walking time in minutes in your private copy. RMV takes precedence over MVV.
RMV_STOPS = {}

# Paste the MVV monitor HTML snippet below. Leave it blank to skip MVV entirely.
# You can grab the snippet from https://www.mvv-muenchen.de/ by configuring your stop
# and copying the "embed" HTML.
MVV_HTML = ""

# Optional logging verbosity: DEBUG, INFO, WARNING, ERROR.
LOG_LEVEL = "INFO"

# Optional display readability tuning. Partial refresh is disabled by default
# because this panel's partial waveform produces pale text and must remain
# powered between updates. Quality mode performs a full refresh no more
# often than every five minutes, then immediately powers the panel down.
PARTIAL_REFRESH_ENABLED = False
DISPLAY_MIN_REFRESH = 5 * 60

# Opt in on V2 boards supporting init_fast. Keep partial mode off.
# With five-minute updates, CLEAR_EVERY = 12 adds a white clear hourly.
ADAPTIVE_REFRESH = False

# German word clock and minute dots. Keeps the driver powered between
# five-minute dashboard updates. Leave PARTIAL_REFRESH_ENABLED off for this.
MINUTE_CLOCK = False

# Extra white clear on startup, after recovery, and every sixth full update.
# Set to 1 if your panel needs a white clear before every frame.
CLEAR_EVERY = 6

# These settings apply only when PARTIAL_REFRESH_ENABLED is True.
MAX_PARTIAL_REFRESHES = 5
FULL_REFRESH = 10 * 60
CONTENT_FULL_REFRESH = 5 * 60

# Use the +/-15 V source levels specified by the controller datasheet and used
# by Waveshare's C, STM32, and Arduino drivers. False restores the lower,
# asymmetric voltage pair from Waveshare's Python driver for comparison only.
DISPLAY_HIGH_CONTRAST = True

# Optional hardware setting: disable the Raspberry Pi onboard status LEDs at startup.
DISABLE_RPI_STATUS_LEDS = True
