# My E-Ink Statusboard

The Waveshare 7.5" V2 panel displays a German-language clock, local weather and upcoming departures. The one-bit forecast shows temperatures along the curve and hourly precipitation as bars. The droplet appears for measurable precipitation and shows the twelve-hour total.

[Release notes](CHANGELOG.md)

## Setup and privacy

1. On a new installation, copy `local_settings.example.py` to `local_settings.py`. Keep your existing private file when upgrading. Git ignores it and the `previews/` directory.
2. Set `TZ`, `LAT` and `LON` only in your private file. The weather request sends the timezone and coordinates rounded to two decimal places to Open-Meteo. The board omits the location heading.
3. For RMV, set `RMV_STOPS` to a dictionary of up to three short Frankfurt stop names and walking times in minutes. For example, `{"Hauptbahnhof": 5, "Hauptwache": 3}` selects departures at least five and three minutes away, respectively. The board sends each stop name to InfraNode with the prefix `Frankfurt (Main)`. Walking times stay local.
4. For MVV, leave `RMV_STOPS` empty or undefined and paste the MVV monitor embed into `MVV_HTML`. The board sends the configured station IDs to MVV. An active RMV configuration takes precedence over a saved MVV monitor. Leave both empty to skip transit requests.
5. On Raspberry Pi OS, run `sudo ./setup.sh` to install dependencies and enable SPI. Reboot if prompted. Run `python3 status.py` to use the display.

The physical panel still shows live departures, which can identify the area. Use the offline previews for sharing. Transfer `local_settings.py` separately when moving to another Pi. Keep the bundled [Allo Variable font and license](pic/allo/) with the application. The board uses [Allo](https://github.com/joshpuckett/allo/tree/966975b4ea954dcdbb8eabd15e4fbfa313433775) by Josh Puckett with rounder clock numerals, fixed time columns and lighter text for destinations. After updating an existing installation, run `sudo systemctl restart statusboard.service`.

## Leave-now commute estimates

The optional **Arbeitsweg** section shows travel minutes and the arrival time if you leave at the displayed time. Set up to two routes in `local_settings.py` using labels you are comfortable showing on the panel.

```python
COMMUTES = {
    "Office": {"minutes": 25, "destination": (51.10, 13.65)},
    "Studio": {"minutes": 18},
}
```

- With no key, the board uses the driving minutes you supply and calculates arrival locally. No routing requests are sent. The sample values are illustrative. To estimate a baseline, you can use [OpenStreetMap directions](https://www.openstreetmap.org/directions) between public landmarks. Map data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright). [Suggest a correction](https://www.openstreetmap.org/fixthemap).
- For live traffic run `python3 configure_traffic.py` from the board directory in a terminal as the service user. If using SSH, allocate a terminal with `ssh -t`. Paste a [TomTom Routing key](https://docs.tomtom.com/platform/documentation/my-tomtom/how-to-get-a-tomtom-api-key) at the hidden prompt. The command checks each configured destination before saving an owner-only file at `~/.config/statusboard/tomtom.key`. The board reads it at the next routing refresh. This file takes priority over the optional `TOMTOM_API_KEY` setting. For each [TomTom driving time](https://docs.tomtom.com/routing-api/documentation/tomtom-maps/v1/calculate-route) request the board sends the starting coordinates rounded to three decimal places and the destination coordinates, without the labels.
- Optionally add `"weekday_hours": (7, 19)` to a route for vehicle access Monday through Friday from 07:00 until 19:00 local time. The board marks the gate as closed when the estimated arrival is outside that window. This uses the configured schedule and cannot account for holiday exceptions or temporary changes.
- If traffic is unavailable the board uses the configured baseline. An asterisk identifies the baseline row when only one route has traffic data. Parking, security and walking time are excluded unless you include them in your baseline.

### Traffic schedule and budget

- The board checks both routes every five minutes on weekdays from 05:00 until 10:00 local time. At all other times it checks once per half hour. The displayed TomTom timestamp is the last check. The estimated arrival advances on each screen update using the latest travel duration.
- With two routes and the default timezone, the normal schedule uses up to 5,280 requests per month, allowing for the autumn clock change. Weather and public transport updates are independent.
- A local ceiling of 5,400 attempts over a rolling 31 days covers automatic updates, manual commute snapshots and key verification run by the same OS user on the same device. Each attempt is counted before sending, even if it fails. The board falls back to baseline times if the counter is unavailable or the ceiling is reached.
- The hourly counts live in `~/.local/state/statusboard/routing.sqlite3`, without coordinates or keys. Keep this file when updating. The oldest partially overlapping hour counts in full. Other devices, applications and requests predating the counter are outside its scope.
- Check [TomTom Routing pricing](https://docs.tomtom.com/pricing) and your [account plan](https://docs.tomtom.com/platform/documentation/my-tomtom/plans-balance-and-top-ups). The Freemium plan stops serving requests at its allowance.

## Check the layout without hardware

Use Python 3.9 or newer with Pillow and requests. Generate offline samples for clear weather, rain and a weather outage. Each command writes 800 × 480 one-bit images and larger framed simulations with fixed demonstration data. Run the tests without hardware or network access.

```sh
python3 status.py --preview
python3 status.py --preview previews/rmv --preview-city frankfurt
python3 -m unittest -v
```

For a live weather snapshot, run `python3 status.py --snapshot previews/live.png`. This skips transit requests and hides the departure section. Adding `--include-transit` includes stop and destination details. Commutes require the separate `--include-commutes` flag. Use both for a private copy of the complete panel. Snapshot files are written with owner-only permissions. Keep them inside `previews/` so Git ignores them.

## Refresh and outages

- Quality mode updates every five minutes by default, including network and display time in that interval. Each changed frame uses the full waveform, then the panel powers down. The extra white clear runs on startup, after a failed transfer and once per six full updates. Set `CLEAR_EVERY = 1` to restore a white clear before every update if your panel shows ghosting.
- For a quieter display on V2 panels with fast refresh support, set `ADAPTIVE_REFRESH = True`, `PARTIAL_REFRESH_ENABLED = False` and `CLEAR_EVERY = 12`. At five-minute intervals this schedules one extra white clear per hour. If at most 6% of pixels change, the board can use up to two fast full-screen writes in a row. It restores the normal waveform on the next change after 15 minutes or sooner for larger changes. Both paths power down the panel. A fast transfer error forces a clean redraw and disables fast mode until restart. If text looks faint, disable adaptive mode.
- To show a German word clock with one minute dot at each corner of the 11 × 3 word grid, set `MINUTE_CLOCK = True` with `PARTIAL_REFRESH_ENABLED = False`. The dots fill clockwise from the top left, one per minute, using a small partial update. The dots reset and the phrase changes at :00, :05, :10 and so on. Only those five-minute boundaries trigger dashboard updates, so ETAs and precipitation countdowns reflect the last dashboard refresh. The traffic budget still applies. This mode keeps the panel powered between writes, including when adaptive refresh is enabled. A transfer failure disables minute updates until restart and restores full-screen updates with sleep.
- Optional partial mode checks at minute boundaries and sends only the changed, byte-aligned rectangle. It periodically clears and redraws the whole screen. This mode leaves the display powered and can produce lighter text.
- The board requests current weather, the hourly forecast and precipitation together every five minutes. It fetches departures concurrently and converts minute offsets into approximate local times. Cached trips pass through the walking-time filter on every redraw.
- Each RMV stop has its own cache and retry delay. Failed stops are marked offline. A weather outage keeps the last successful data with a warning. The service logs error types without request URLs.
- The service turns off the Pi status LEDs at startup and restarts the board if the process exits unexpectedly.

## Run on Boot (systemd)
1. Ensure `local_settings.py` is in place and working.
2. Install the service: `sudo ./install_service.sh`.
3. Check status: `sudo systemctl status statusboard.service`.
4. Disable or remove later with `sudo systemctl disable --now statusboard.service`.

## Full Display Reset
Use the standalone reset utility to run the hardware reset sequence, clear the
panel to white with a full waveform, and power the driver board down cleanly:

```sh
sudo systemctl stop statusboard.service
python3 reset_display.py
sudo systemctl start statusboard.service
```

The dashboard service must not access the SPI display while the reset runs. The
utility detects a running service and exits with instructions unless the unsafe
`--ignore-running-service` diagnostic option is supplied.

## Contrast Diagnostic
The diagnostic uses a one-bit image, a clean full refresh, and immediate power
down, so it isolates the panel drive from dashboard rendering and partial-update
artifacts:

```sh
sudo systemctl stop statusboard.service
python3 display_diagnostic.py --profile full
```

The large left rectangle and bottom band must be uniformly deep black. If they
remain gray, check the hardware before tuning software voltages:

1. The driver HAT `Display Config` switch must be at `B / 0.47R` for this 7.5-inch panel.
2. The interface switch must be in 4-line SPI mode because the driver uses a separate D/C signal.
3. Confirm the rear panel label says V2. Panels sold before September 2023 require Waveshare's `7.5V2_old` waveform instead.
4. Check for a stable supply, short display cable, and at least 2.5 V at the panel under refresh load.

To inspect the generated pattern without hardware, run
`python3 display_diagnostic.py --preview diagnostic-pattern.png`.

## Hardware
- [7.5" Waveshare e-Paper HAT V2 (800×480)](https://www.waveshare.com/wiki/7.5inch_e-Paper_HAT_Manual)
- [Raspberry Pi Zero 2 (WH)](https://www.raspberrypi.com/products/raspberry-pi-zero-2-w/)
- Micro-USB power supply

## Data Sources
- [Open-Meteo (DWD ICON)](https://open-meteo.com/en/docs/dwd-api?latitude=48&longitude=11) for weather data.
- [RMV via InfraNode](https://infranode.dev/api/getLiveFrankfurtDepartures/) for Frankfurt departures from Rhein-Main-Verkehrsverbund GmbH.
- [MVV EFA](https://www.mvv-muenchen.de/fahrplanauskunft/fuer-entwickler/homepage-services/index.html) for public transport departures.
