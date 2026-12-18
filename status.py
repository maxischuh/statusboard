#!/usr/bin/env python3
"""
Render weather and public transport on the Waveshare 7.5" e-paper display.

Private details such as timezone, coordinates, and transit configuration live in
`local_settings.py`, which is intentionally gitignored. Copy the example file
and adjust it for your setup before running this script.
"""

import argparse
import base64
import json
import logging
import math
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps

from commute import Commutes, Estimate, check_routes

# ---------------------------------------------------------------------------
# Paths and private settings
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
LIB_DIR = BASE_DIR / "lib"
PIC_DIR = BASE_DIR / "pic"

if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

# A settings file can contain coordinates or a transit embed. Do not copy it
# into __pycache__ or include the source line in a syntax-error traceback.
_original_bytecode_flag = sys.dont_write_bytecode
try:
    sys.dont_write_bytecode = True
    import local_settings as _local_settings
except ModuleNotFoundError as exc:
    if exc.name != "local_settings":
        raise SystemExit("Unable to load a dependency of local_settings.py.") from None
    _local_settings = None
except Exception:
    raise SystemExit("Unable to load local_settings.py. Check the file locally.") from None
finally:
    sys.dont_write_bytecode = _original_bytecode_flag


def _require_setting(name: str):
    if _local_settings is None:
        raise SystemExit(
            "Missing local_settings.py. Copy local_settings.example.py, adjust it, and keep it out of git."
        )
    if not hasattr(_local_settings, name):
        raise SystemExit(f"local_settings.py must define `{name}`.")
    return getattr(_local_settings, name)


def _optional_setting(name: str, default):
    if _local_settings is None:
        return default
    return getattr(_local_settings, name, default)


def require_runtime_settings():
    _require_setting("TZ")
    _require_setting("LAT")
    _require_setting("LON")
    if not (-90 <= LAT <= 90 and -180 <= LON <= 180):
        raise SystemExit("Check LAT and LON in local_settings.py.")
    try:
        check_routes(COMMUTES)
    except (ValueError, TypeError, KeyError):
        raise SystemExit("Check COMMUTES in local_settings.py. Use up to two named routes with positive minutes.") from None
    if not isinstance(RMV_STOPS, dict) or len(RMV_STOPS) > 3 or any(
        not isinstance(stop, str) or not stop.strip() or not isinstance(walk, int) or walk < 0
        for stop, walk in RMV_STOPS.items()
    ):
        raise SystemExit("RMV_STOPS must map up to three stop names to nonnegative walking minutes.")


TZ = str(_optional_setting("TZ", "Europe/Berlin"))
try:
    LAT = float(_optional_setting("LAT", 0.0))
    LON = float(_optional_setting("LON", 0.0))
except (TypeError, ValueError):
    raise SystemExit("Check LAT and LON in local_settings.py.") from None
COMMUTES = _optional_setting("COMMUTES", {})
TOMTOM_API_KEY = str(_optional_setting("TOMTOM_API_KEY", "")).strip()
RMV_STOPS = _optional_setting("RMV_STOPS", {})
MVV_HTML = str(_optional_setting("MVV_HTML", "")).strip()

# Make sure the board uses the configured timezone.
os.environ["TZ"] = TZ
if hasattr(time, "tzset"):
    time.tzset()


# ---------------------------------------------------------------------------
# Display constants
# ---------------------------------------------------------------------------
W, H = 800, 480

WX_REFRESH = 5 * 60
TRANSIT_REFRESH = 120
FULL_REFRESH = int(_optional_setting("FULL_REFRESH", 10 * 60))
CONTENT_FULL_REFRESH = int(_optional_setting("CONTENT_FULL_REFRESH", 5 * 60))
MAX_PARTIAL_REFRESHES = int(_optional_setting("MAX_PARTIAL_REFRESHES", 5))
DISPLAY_HIGH_CONTRAST = bool(_optional_setting("DISPLAY_HIGH_CONTRAST", True))
PARTIAL_REFRESH_ENABLED = bool(_optional_setting("PARTIAL_REFRESH_ENABLED", False))
MINUTE_CLOCK = bool(_optional_setting("MINUTE_CLOCK", False)) and not PARTIAL_REFRESH_ENABLED
ADAPTIVE_REFRESH = bool(_optional_setting("ADAPTIVE_REFRESH", False))
CLEAR_EVERY = max(1, int(_optional_setting("CLEAR_EVERY", 6)))
DISPLAY_MIN_REFRESH = max(3 * 60, int(_optional_setting("DISPLAY_MIN_REFRESH", 5 * 60)))

RAIN_THRESHOLD_MM = 0.1
RAIN_WINDOW_STEPS = 8
FORECAST_HOURS = 13

MVV_EFA_URL = "https://efa.mvv-muenchen.de/ng/XML_DM_REQUEST"
MVV_FETCH_LIMIT_MARGIN = 3
TRANSIT_RETRY_BASE = 5 * 60
TRANSIT_RETRY_MAX = 30 * 60
STATUS_LOG_INTERVAL = 60 * 60

REQUEST_TIMEOUT = 10
DISPLAY_MAX_RETRIES = 2
DISPLAY_RECOVERY_SLEEP = 5
LOG_LEVEL = str(_optional_setting("LOG_LEVEL", "INFO")).upper()
DISABLE_RPI_STATUS_LEDS = bool(_optional_setting("DISABLE_RPI_STATUS_LEDS", True))
RPI_STATUS_LED_NAMES = ("led0", "led1", "ACT", "PWR")

RESAMPLE_NEAREST = getattr(Image, "Resampling", Image).NEAREST


def _load_font(size, weight=540, roundness=65, optical=14):
    font = ImageFont.truetype(str(PIC_DIR / "allo" / "AlloVariable.ttf"), size)
    # Allo variable axes in file order: opsz, wght, ROND.
    font.set_variation_by_axes([optical, weight, roundness])
    return font


FONT_TIME = _load_font(108, 680, 100, 32)
FONT_TEMP = _load_font(78, 620, 98, 32)
FONT_HEADING = _load_font(22, 710, 85, 20)
FONT_BODY = _load_font(21, 480, 65, 17)
FONT_CAPTION = _load_font(19)
FONT_SMALL = _load_font(17, 550, 68)
FONT_DATE = _load_font(21, 570, 76)
FONT_BADGE = _load_font(18, 660, 82)
FONT_DEPARTURE = _load_font(23, 635, 84, 20)


WMO_DE = {
    0: "Klar",
    1: "Überwiegend klar",
    2: "Teilweise bewölkt",
    3: "Bedeckt",
    45: "Nebel",
    48: "Nebel mit Reif",
    51: "Leichter Nieselregen",
    53: "Nieselregen",
    55: "Starker Nieselregen",
    56: "Gefr. Nieselregen",
    57: "Gefr. Nieselregen",
    61: "Leichter Regen",
    63: "Mäßiger Regen",
    65: "Starker Regen",
    66: "Gefrierender Regen",
    67: "Starker gefr. Regen",
    71: "Leichter Schneefall",
    73: "Mäßiger Schneefall",
    75: "Starker Schneefall",
    77: "Schneekörner",
    80: "Leichte Schauer",
    81: "Schauer",
    82: "Starke Schauer",
    85: "Leichte Schneeschauer",
    86: "Starke Schneeschauer",
    95: "Gewitter",
    96: "Gewitter m. kleinem Hagel",
    99: "Gewitter m. Hagel",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def de_date_local(now_ts=None) -> str:
    ts = time.time() if now_ts is None else now_ts
    date = datetime.fromtimestamp(ts)
    weekdays = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")
    months = ("Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August",
              "September", "Oktober", "November", "Dezember")
    return f"{weekdays[date.weekday()]}, {date.day}. {months[date.month - 1]}"


def disable_raspberry_pi_status_leds(*, force=False) -> bool:
    if not force and not DISABLE_RPI_STATUS_LEDS:
        return False

    led_root = Path("/sys/class/leds")
    if not led_root.exists():
        logging.debug("No sysfs LED directory found; skipping Raspberry Pi LED shutdown.")
        return False

    disabled = []
    failures = []
    seen = set()
    for led_name in RPI_STATUS_LED_NAMES:
        led_dir = led_root / led_name
        if not led_dir.exists():
            continue

        try:
            led_key = led_dir.resolve()
        except OSError:
            led_key = led_dir
        if led_key in seen:
            continue
        seen.add(led_key)

        try:
            trigger_path = led_dir / "trigger"
            if trigger_path.exists():
                trigger_path.write_text("none\n", encoding="ascii")
            brightness_path = led_dir / "brightness"
            if brightness_path.exists():
                brightness_path.write_text("0\n", encoding="ascii")
            disabled.append(led_name)
        except OSError as exc:
            failures.append(f"{led_name}: {exc}")

    if disabled:
        logging.info("Raspberry Pi status LEDs disabled: %s", ", ".join(disabled))
    if failures:
        logging.warning("Could not disable Raspberry Pi status LEDs: %s", "; ".join(failures[:3]))
    return bool(disabled)


def fetch_current_weather():
    import requests

    url = "https://api.open-meteo.com/v1/dwd-icon"
    params = {
        "latitude": round(LAT, 2),
        "longitude": round(LON, 2),
        "timezone": TZ,
        "timeformat": "unixtime",
        "minutely_15": ["precipitation", "snowfall"],
        "forecast_minutely_15": RAIN_WINDOW_STEPS + 2 + math.ceil(WX_REFRESH / 900),
        "current": [
            "temperature_2m",
            "apparent_temperature",
            "precipitation",
            "weather_code",
            "is_day",
            "wind_speed_10m",
        ],
        "hourly": ["temperature_2m", "precipitation"],
        "forecast_hours": FORECAST_HOURS,
    }
    resp = requests.get(url, params=params, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    payload = resp.json()
    current = payload.get("current") or {}
    hourly = payload.get("hourly") or {}
    if current.get("temperature_2m") is None:
        raise ValueError("Missing current weather")
    return {
        "minutely_15": payload.get("minutely_15") or {},
        "temp": current.get("temperature_2m"),
        "feels": current.get("apparent_temperature"),
        "precip": current.get("precipitation"),
        "code": current.get("weather_code"),
        "is_day": current.get("is_day"),
        "wind": current.get("wind_speed_10m"),
        "forecast": {
            "time": (hourly.get("time") or [])[:FORECAST_HOURS],
            "temperature": (hourly.get("temperature_2m") or [])[:FORECAST_HOURS],
            "precipitation": (hourly.get("precipitation") or [])[:FORECAST_HOURS],
        },
    }


def rain_start_for(data, now, threshold=RAIN_THRESHOLD_MM):
    """Return the start of the first wet quarter hour, or None for a dry forecast."""
    times = data.get("time") or []
    prec = data.get("precipitation") or []

    end = now + RAIN_WINDOW_STEPS * 900
    covered = now
    for stamp, amount in zip(times, prec):
        if stamp <= now:
            continue
        if stamp - 900 > covered or amount is None or not math.isfinite(amount):
            break
        covered = stamp
        if amount >= threshold and stamp - 900 < end:
            return stamp - 900
        if stamp >= end:
            return None
    raise ValueError("Incomplete precipitation forecast")


# ---------------------------------------------------------------------------
# MVV widget helpers
# ---------------------------------------------------------------------------
def decode_mvv_monitor_config(html_text):
    if not html_text:
        return None

    candidates = []
    for pattern in (
        r'monitor-configuration=["\']([^"\']+)["\']',
        r'MONITOR_CONFIGURATION\s*=\s*["\']([^"\']+)["\']',
    ):
        candidates.extend(re.findall(pattern, html_text))
    candidates.extend(re.findall(r"[A-Za-z0-9+/=]{80,}", html_text))

    for raw in candidates:
        value = raw.strip()
        padding = "=" * (-len(value) % 4)
        for encoding in ("utf-8", "latin-1"):
            try:
                decoded = base64.b64decode(value + padding).decode(encoding)
                data = json.loads(decoded)
            except Exception:
                continue
            if isinstance(data, dict) and data.get("stations"):
                return data
    return None


def load_mvv_config(state):
    config = state.get("config")
    if config is not None:
        return config
    config = decode_mvv_monitor_config(MVV_HTML)
    if not config:
        raise RuntimeError("MVV Monitor-Konfiguration nicht lesbar")
    state["config"] = config
    logging.info("Transit configuration loaded")
    return config


def selected_line_keys(station_config):
    lines = station_config.get("lines") or station_config.get("allLines") or []
    keys = set()
    for line in lines:
        stateless = line.get("stateless")
        number = line.get("number")
        direction = line.get("direction")
        if stateless:
            keys.add(("stateless", stateless))
        if number:
            keys.add(("number", number))
        if number and direction:
            keys.add(("number_direction", number, direction))
    return keys


def line_is_selected(serving_line, keys):
    if not keys:
        return True
    number = serving_line.get("number") or serving_line.get("lineDisplay")
    direction = serving_line.get("direction")
    stateless = serving_line.get("stateless")
    return (
        ("stateless", stateless) in keys
        or ("number", number) in keys
        or ("number_direction", number, direction) in keys
    )


def fetch_mvv_station_departures(station_config, max_results):
    import urllib.parse
    import urllib.request

    station = station_config.get("station") or {}
    station_id = station.get("id") or station.get("stateless") or (station.get("ref") or {}).get("id")
    if not station_id:
        return []

    params = {
        "outputFormat": "JSON",
        "language": "de",
        "mode": "direct",
        "type_dm": "stop",
        "name_dm": station_id,
        "useRealtime": "1",
        "limit": str(max_results + MVV_FETCH_LIMIT_MARGIN),
    }
    url = MVV_EFA_URL + "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=REQUEST_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    lead_time = int(station_config.get("leadTimeMinutes") or 0)
    line_keys = selected_line_keys(station_config)
    rows = []
    for departure in data.get("departureList") or []:
        serving_line = departure.get("servingLine") or {}
        if not line_is_selected(serving_line, line_keys):
            continue

        countdown = departure.get("countdown")
        try:
            minutes = int(countdown)
        except (TypeError, ValueError):
            continue
        if minutes < lead_time:
            continue

        line = serving_line.get("number") or serving_line.get("lineDisplay") or serving_line.get("name")
        destination = serving_line.get("direction") or departure.get("nameWO")
        if not line or not destination:
            continue
        rows.append(
            {
                "line": str(line),
                "product": serving_line.get("product") or serving_line.get("type"),
                "destination": str(destination),
                "minutes": minutes,
                "platform": departure.get("platform") or departure.get("platformName"),
            }
        )
    return rows


def fetch_mvv_departures(config):
    max_results = int(config.get("maxResults") or 5)
    rows = []
    for station_config in config.get("stations") or []:
        rows.extend(fetch_mvv_station_departures(station_config, max_results))
    rows.sort(key=lambda row: row["minutes"])
    return rows[:max_results]


def short_destination(name):
    name = name.removeprefix("Frankfurt (Main) ").strip()
    name = name.replace("Bad Homburg v.d.H. Bad Homburg", "Bad Homburg")
    name = name.replace("Bad Homburg v.d.H.-", "Bad Homburg-").removesuffix(" (U)")
    name = name.replace("Offenbach (Main)-Westend Offenbach", "Offenbach")
    return name.replace("Hauptbahnhof", "Hbf").replace(" Bahnhof", " Bf.")


def fetch_rmv_departures(stop):
    """InfraNode supplies RMV offsets relative to the retrieved board, including delays."""
    import requests

    response = requests.get(
        "https://infranode.dev/api/v1/live/frankfurt-am-main/departures",
        params={"station": f"Frankfurt (Main) {stop}"},
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    result = response.json()
    status = result["meta"]["source_status"]
    if status == "no_data":
        return []
    if status != "ok":
        raise RuntimeError(f"RMV source status {status}")

    data = result["data"]
    retrieved = datetime.fromisoformat(data["retrieved_at"].replace("Z", "+00:00")).timestamp()
    rows = []
    for item in data["payload"]["departures"]:
        minutes = item.get("in_minutes")
        line = str(item.get("line") or "").strip()
        destination = short_destination(item.get("direction") or "")
        if not line or not destination or destination == stop or not isinstance(minutes, int) or minutes < 0:
            continue
        rows.append({
            "line": line,
            "destination": destination,
            "at": retrieved + minutes * 60,
        })
    return sorted(rows, key=lambda row: row["at"])


def cached_departures(state, fetcher):
    """Cache each board independently so a single outage doesn't hide the other stops."""
    now = time.monotonic()
    if now >= state.get("next_attempt", 0):
        try:
            rows = fetcher()
        except Exception as exc:
            failures = state.get("failures", 0) + 1
            state["failures"] = failures
            state["next_attempt"] = now + min(TRANSIT_RETRY_MAX, TRANSIT_RETRY_BASE * failures)
            logging.warning("Departure update failed: %s", type(exc).__name__)
        else:
            state.update(departures=rows, failures=0, next_attempt=now + TRANSIT_REFRESH)
    return state.get("departures", [])


@dataclass
class DepartureBoard:
    stop: str
    walk: int
    rows: list
    failed: bool = False

    def upcoming(self, now_ts):
        # Apply the walk to the displayed minute on every redraw, including cached results.
        return [row for row in self.rows if row["at"] // 60 >= now_ts // 60 + self.walk]


def get_departure_boards(cache, pool=None):
    boards = []
    if RMV_STOPS:
        def get_stop(stop):
            state = cache.setdefault(stop, {})
            rows = cached_departures(state, lambda: fetch_rmv_departures(stop))
            return DepartureBoard(stop, RMV_STOPS[stop], rows, bool(state.get("failures")))

        # One cache per stop. map keeps configured order even if responses arrive out of order.
        return list(pool.map(get_stop, RMV_STOPS) if pool else map(get_stop, RMV_STOPS))
    elif MVV_HTML:
        def fetch_monitor():
            rows = fetch_mvv_departures(load_mvv_config(cache))
            retrieved = time.time()
            for row in rows:
                row["at"] = retrieved + row["minutes"] * 60
            return rows

        rows = cached_departures(cache, fetch_monitor)
        boards.append(DepartureBoard("", 0, rows, bool(cache.get("failures"))))
    return boards


# ---------------------------------------------------------------------------
# Drawing helpers
# ---------------------------------------------------------------------------
def text_width(draw, text, font):
    box = draw.textbbox((0, 0), text, font=font)
    return box[2] - box[0]


def ellipsize(draw, text, font, max_width):
    if text_width(draw, text, font) <= max_width:
        return text
    suffix = "…"
    if text_width(draw, suffix, font) > max_width:
        return ""
    for idx in range(len(text), -1, -1):
        candidate = text[:idx].rstrip() + suffix
        if text_width(draw, candidate, font) <= max_width:
            return candidate
    return suffix


def smooth_curve_points(points, samples_per_segment=6):
    """Return a Catmull-Rom interpolation through the supplied plot points."""
    if len(points) < 3:
        return points

    smoothed = []
    for idx in range(len(points) - 1):
        p0 = points[max(0, idx - 1)]
        p1 = points[idx]
        p2 = points[idx + 1]
        p3 = points[min(len(points) - 1, idx + 2)]
        for step in range(samples_per_segment):
            t = step / samples_per_segment
            t2 = t * t
            t3 = t2 * t
            x = 0.5 * (
                (2 * p1[0])
                + (-p0[0] + p2[0]) * t
                + (2 * p0[0] - 5 * p1[0] + 4 * p2[0] - p3[0]) * t2
                + (-p0[0] + 3 * p1[0] - 3 * p2[0] + p3[0]) * t3
            )
            y = 0.5 * (
                (2 * p1[1])
                + (-p0[1] + p2[1]) * t
                + (2 * p0[1] - 5 * p1[1] + 4 * p2[1] - p3[1]) * t2
                + (-p0[1] + 3 * p1[1] - 3 * p2[1] + p3[1]) * t3
            )
            smoothed.append((round(x), round(y)))
    smoothed.append(points[-1])
    return smoothed


def label(draw, x, y, text, font=FONT_BODY, *, align="l", width=None, ink=0):
    if width:
        text = ellipsize(draw, text, font, width)
    draw.text((x, y), text, anchor=align + "m", font=font, fill=ink)


def time_words(stamp):
    now = time.localtime(stamp)
    slot = now.tm_min // 5
    hours = ("ZWÖLF", "EINS", "ZWEI", "DREI", "VIER", "FÜNF", "SECHS",
             "SIEBEN", "ACHT", "NEUN", "ZEHN", "ELF")
    prefix = ("ES IST", "FÜNF NACH", "ZEHN NACH", "VIERTEL NACH", "ZWANZIG NACH",
              "FÜNF VOR HALB", "HALB", "FÜNF NACH HALB", "ZWANZIG VOR",
              "VIERTEL VOR", "ZEHN VOR", "FÜNF VOR")[slot]
    hour = hours[(now.tm_hour + (slot >= 5)) % 12]
    if slot == 0:
        hour = "EIN UHR" if hour == "EINS" else hour + " UHR"
    return prefix, hour


FONT_ACTIVE = _load_font(23, 760, 88, 22)
FONT_IDLE = _load_font(16, 360, 65, 16)


def word_grid(stamp):
    prefix, hour = time_words(stamp)
    parts = prefix.split()
    number = parts[0] if parts[0] not in ("ES", "HALB") else ""
    relation = parts[1:] if number else parts
    name = hour.split()[0]
    # Fit the current hour, an unlit companion and UHR into twelve cells.
    companion = {3: "SIEBEN", 4: "ZWÖLF", 5: "ACHT", 6: "ELF"}[len(name)]
    return (
        (("ES", True), ("IST", True), (number or "VIERTEL", bool(number)),
         ("ELF" if len(number) == 4 else "", False)),
        (("NACH", "NACH" in relation), ("T", False), ("VOR", "VOR" in relation),
         ("HALB", "HALB" in relation)),
        ((companion, False), (name, True), ("UHR", hour.endswith("UHR"))),
    )


def draw_word_clock(draw, stamp):
    for row, words in enumerate(word_grid(stamp)):
        col = 0
        y = 68 + row * 35
        for word, active in words:
            if active:
                draw.rounded_rectangle((20 + col * 25, y - 15, 17 + (col + len(word)) * 25, y + 15),
                                       radius=5, fill=0)
            for letter in word:
                label(draw, 31 + col * 25, y - 1, letter, FONT_ACTIVE if active else FONT_IDLE,
                      align="m", ink=255 if active else 0)
                col += 1


def draw_time(draw, y, timestamp, *, large=False):
    # Fixed digit centers keep colons aligned even when several times contain 1.
    clock = time.strftime("%H:%M", time.localtime(timestamp))
    centers = (54, 118, 169, 220, 284) if large else (718, 734, 746, 758, 774)
    font = FONT_TIME if large else FONT_DEPARTURE
    for x, digit in zip(centers, clock):
        lift = (11 if large else 2) if digit == ":" else 0
        label(draw, x, y - lift, digit, font, align="m")


def draw_weather_icon(draw, x, y, code, day):
    if code not in WMO_DE:
        return
    if code in (0, 1, 2):
        cx, cy = (x, y) if code == 0 else (x - 15, y - 12)
        radius = 23 if code == 0 else 17
        if day:
            draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), outline=0, width=5)
            for i in range(8):
                angle = math.pi * i / 4
                ray = [(round(cx + r * math.cos(angle)), round(cy + r * math.sin(angle)))
                       for r in (radius + 5, radius + 14)]
                draw.line(ray, fill=0, width=4)
        else:
            r = radius + 7
            draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=0)
            draw.ellipse((cx - r // 2, cy - r - 9, cx + 2 * r, cy + r // 2), fill=255)
        if code == 0:
            return

    # Overlapping silhouettes form a continuous contour, even on a one-bit panel.
    baseline = y + (26 if code < 3 else 21 if code == 3 else 6)
    for inset, color in ((0, 0), (5, 255)):
        for dx, r in ((-21, 17), (4, 25), (25, 16)):
            draw.ellipse((x + dx - r + inset, baseline - 2 * r + inset,
                          x + dx + r - inset, baseline - inset), fill=color)
        draw.rectangle((x - 21, baseline - 17, x + 25, baseline - inset), fill=color)

    if code in (45, 48):
        for dy in (10, 20):
            draw.line((x - 28, baseline + dy, x + 28, baseline + dy), fill=0, width=4)
    elif code >= 95:
        draw.polygon([(x, y), (x + 13, y), (x + 3, y + 15), (x + 14, y + 15),
                      (x - 9, y + 39), (x - 3, y + 22), (x - 14, y + 22)], fill=0)
    elif code >= 51:
        for dx in (-20, 0, 20):
            if 71 <= code <= 77 or code in (85, 86):
                draw.ellipse((x + dx - 4, y + 17, x + dx + 4, y + 25), fill=0)
            else:
                draw.line((x + dx + 4, y + 14, x + dx - 3, y + 30), fill=0, width=5)


def draw_drop(draw, x, y):
    draw.polygon([(x, y - 10), (x - 6, y + 1), (x + 6, y + 1)], fill=0)
    draw.ellipse((x - 6, y - 3, x + 6, y + 9), fill=0)


def draw_forecast(draw, forecast, now_ts):
    temps = forecast.get("temperature") or []
    rain = forecast.get("precipitation") or []
    times = forecast.get("time") or []
    valid = [v for v in temps if isinstance(v, (int, float)) and math.isfinite(v)]
    if not valid:
        label(draw, 170, 400, "Keine Stundenprognose", FONT_CAPTION, align="m")
        return

    # Keep missing samples in their hourly slots, including across midnight.
    middle = (max(valid) + min(valid)) / 2
    span = max(4, max(valid) - min(valid))
    peak = max([1] + [v for v in rain[1:] if isinstance(v, (int, float)) and math.isfinite(v)])
    segment = []
    for i in range(FORECAST_HOURS):
        x = 43 + i * 21
        if i % 3 == 0:
            stamp = times[i] if i < len(times) else now_ts + 3600 * i
            hour = datetime.fromtimestamp(stamp).strftime("%H")
            label(draw, x, 456, hour, FONT_SMALL, align="m")
        if 0 < i < len(rain) and rain[i] is not None and math.isfinite(rain[i]) and rain[i] > 0:
            height = max(2, round(19 * rain[i] / peak))
            draw.rectangle((x - 16, 436 - height, x - 5, 436), fill=0)
        if i < len(temps) and temps[i] is not None and math.isfinite(temps[i]):
            y = round(394 - (temps[i] - middle) * 34 / span)
            segment.append((x, y))
            if i % 3 == 0:
                draw.ellipse((x - 4, y - 4, x + 4, y + 4), fill=0)
                label(draw, x, y - 18, f"{round(temps[i])}°", FONT_CAPTION, align="m")
        else:
            if len(segment) > 1:
                draw.line(smooth_curve_points(segment), fill=0, width=3)
            segment = []
    if len(segment) > 1:
        draw.line(smooth_curve_points(segment), fill=0, width=3)
    draw.line((30, 437, 308, 437), fill=0)


def precipitation_summary(data, start, now):
    if start is None:
        return "2 Std. trocken"
    # Amounts describe the quarter hour ending at each timestamp.
    kind = "Niederschlag"
    for stamp, snow in zip(data.get("time") or [], data.get("snowfall") or []):
        if stamp == start + 900 and isinstance(snow, (int, float)) and math.isfinite(snow):
            kind = "Schnee" if snow > 0 else "Regen"
            break
    minutes = math.ceil((start - now) / 60)
    return f"{kind} in {minutes} Min." if minutes > 0 else f"{kind} jetzt"


def draw_weather(draw, weather, rain_start, err, now_ts):
    if MINUTE_CLOCK:
        draw_word_clock(draw, now_ts)
    else:
        draw_time(draw, 105, now_ts, large=True)
    if not weather:
        label(draw, 169, 255, "Wetter nicht verfügbar", align="m")
        return
    code = weather.get("code")
    draw_weather_icon(draw, 87, 208, code, weather.get("is_day") != 0)
    temp, feels, wind = (weather.get(k) for k in ("temp", "feels", "wind"))
    label(draw, 229, 207, f"{round(temp)}°" if temp is not None else "–", FONT_TEMP, align="m")
    label(draw, 169, 266, WMO_DE.get(code, "Wetter unbekannt"), FONT_HEADING, align="m", width=306)
    metrics = []
    if feels is not None and (temp is None or round(feels) != round(temp)):
        metrics.append(f"Gefühlt {round(feels)}°")
    if wind is not None:
        metrics.append(f"Wind {round(wind)} km/h")
    label(draw, 169, 294, "  ·  ".join(metrics), FONT_CAPTION, align="m", width=300)
    if err:
        summary = "Wetterupdate fehlt"
    else:
        summary = precipitation_summary(weather.get("minutely_15") or {}, rain_start, now_ts)
    forecast = weather.get("forecast") or {}
    # Precipitation is accumulated over the preceding hour. Skip the first,
    # already elapsed interval when summing the next twelve.
    rain = (forecast.get("precipitation") or [])[1:FORECAST_HOURS]
    complete = len(rain) == FORECAST_HOURS - 1 and all(
        isinstance(v, (int, float)) and math.isfinite(v) for v in rain
    )
    total = sum(rain) if complete else 0
    if total > 0 and text_width(draw, summary, FONT_SMALL) <= 165:
        draw_drop(draw, 30, 331)
        amount = f"{total:.1f}".replace(".", ",")
        label(draw, 44, 332, amount + " mm / 12 h", FONT_SMALL, width=102)
        label(draw, 316, 332, summary, FONT_SMALL, align="r")
    else:
        label(draw, 169, 332, summary, FONT_CAPTION, align="m")
    draw_forecast(draw, forecast, now_ts)


def draw_commutes(draw, estimates, now_ts):
    top = 465 - 39 - len(estimates) * 38
    draw.line((361, top, 778, top), fill=0, width=2)
    label(draw, 361, top + 20, "Arbeitsweg", FONT_HEADING)
    live_count = sum(item.traffic for item in estimates)
    source = "Offline"
    if live_count:
        checked = max(item.checked_at for item in estimates if item.traffic)
        source = "TomTom " + time.strftime("%H:%M", time.localtime(checked))
        if live_count < len(estimates):
            source += " · * offline"
    label(draw, 778, top + 20, source, FONT_SMALL, align="r")
    for i, item in enumerate(estimates):
        y = top + 57 + i * 38
        if item.outside_hours(now_ts):
            label(draw, 361, y, item.label, FONT_CAPTION, width=135)
            label(draw, 552, y, "Tor zu", FONT_SMALL, align="r")
        else:
            label(draw, 361, y, item.label, FONT_BODY, width=188)
        mark = "*" if live_count and not item.traffic else ""
        label(draw, 659, y, f"{item.minutes} Min.{mark}", FONT_CAPTION, align="r")
        draw.line((673, y + 1, 693, y + 1), fill=0, width=2)
        draw.line([(686, y - 5), (693, y + 1), (686, y + 7)], fill=0, width=2)
        draw_time(draw, y, item.arrival(now_ts))
    return top


def transit_mode(line, product=None):
    # MVV may supply a product. RMV only provides the line identifier.
    name = str(product or "").lower().replace("-", "")
    if name in ("ubahn", "subway", "metro"):
        return "subway"
    if name in ("sbahn", "suburban"):
        return "suburban"
    if name in ("tram", "straßenbahn", "strassenbahn"):
        return "tram"
    if name.endswith("bus"):
        return "bus"
    if name in ("zug", "train", "bahn", "regionalzug"):
        return "rail"
    code = "".join(line.upper().split())
    if code.startswith(("RE", "RB", "IC", "EC", "RJ", "HLB")):
        return "rail"
    if code.startswith("U") and code[1:].isdigit():
        return "subway"
    if code.startswith("S") and code[1:].isdigit():
        return "suburban"
    if code.startswith(("M", "X", "N")) and code[1:].isdigit():
        return "bus"
    if code.isdecimal():
        number = int(code)
        if 11 <= number <= 21 or number in (25, 26, 27, 28):
            return "tram"
        if number >= 30:
            return "bus"
    return "other"


def draw_line_badge(draw, row, y, half):
    mode = transit_mode(row["line"], row.get("product"))
    left, right, top, bottom = 361, 415, y - half, y + half
    solid = mode in ("subway", "suburban", "tram")
    if mode == "tram":
        draw.polygon([(left + 8, top), (right, top), (right - 8, bottom), (left, bottom)], fill=0)
    elif mode == "rail":
        draw.polygon([(left + 6, top), (right - 6, top), (right, top + 6),
                      (right, bottom - 6), (right - 6, bottom), (left + 6, bottom),
                      (left, bottom - 6), (left, top + 6)], outline=0, width=2)
    else:
        radius = half if mode in ("bus", "suburban") else 2
        draw.rounded_rectangle((left, top, right, bottom), radius=radius,
                               fill=0 if solid else 255, outline=0, width=2)
    line = "".join(row["line"].split())
    font = FONT_BADGE if len(line) <= 3 else FONT_SMALL
    label(draw, 388, y - 1, line, font, align="m", ink=255 if solid else 0, width=46)


def draw_departures(draw, boards, now_ts, commutes=()):
    bottom = draw_commutes(draw, commutes, now_ts) if commutes else 463
    if not boards:
        message = "Abfahrten ausgeblendet" if boards is None else "Keine Haltestelle eingerichtet"
        label(draw, 570, bottom // 2, message, align="m")
        return
    section_height = (bottom - 5) // len(boards)
    compact = section_height < 130
    row_step, first, half_badge = (34, 55, 13) if compact else (39, 62, 14)
    for i, board in enumerate(boards):
        top = 5 + i * section_height
        if i:
            draw.line((361, top, 778, top), fill=0)
        heading = board.stop or "Nächste Fahrten"
        heading_y = top + 22
        label(draw, 362, heading_y, heading, FONT_HEADING, width=310 if board.failed else 416)
        if board.failed:
            label(draw, 778, heading_y, "Offline", FONT_SMALL, align="r")
        available = board.upcoming(now_ts)
        if not available:
            message = "Keine Daten" if board.failed else "Keine Abfahrten"
            label(draw, 362, top + 67, message, FONT_CAPTION)
            continue
        limit = 1 + (section_height - first - half_badge - 3) // row_step
        for index, row in enumerate(available[:limit]):
            y = top + first + index * row_step
            draw_line_badge(draw, row, y, half_badge)
            label(draw, 428, y, row["destination"], width=270)
            draw_time(draw, y, row["at"])


def draw_dashboard(img, weather, rain_start, weather_err, boards, now_ts, commutes=()):
    layer = Image.new("L", (W, H), 255)
    draw = ImageDraw.Draw(layer)
    date = de_date_local(now_ts)
    date_font = FONT_DATE if text_width(draw, date, FONT_DATE) <= 308 else FONT_CAPTION
    label(draw, 169, 28, date, date_font, align="m")
    draw.line((339, 17, 339, 464), fill=0)
    draw_weather(draw, weather, rain_start, weather_err, now_ts)
    draw_departures(draw, boards, now_ts, commutes)
    # Threshold antialiased glyph coverage once, without dithering the panel.
    img.paste(layer.point(lambda gray: 255 if gray >= 142 else 0, "1"))


def simulate_screen(panel_img, scale=2):
    scale = max(1, int(scale))
    panel = panel_img.convert("L").resize((W * scale, H * scale), resample=RESAMPLE_NEAREST)
    screen = ImageOps.colorize(panel, black=(24, 24, 22), white=(240, 238, 225))

    bezel = 44 * scale
    shadow = 10 * scale
    canvas = Image.new("RGB", (screen.width + bezel * 2 + shadow, screen.height + bezel * 2 + shadow), (226, 224, 215))
    draw = ImageDraw.Draw(canvas)

    device_box = (shadow, shadow, canvas.width - shadow, canvas.height - shadow)
    draw.rounded_rectangle(device_box, radius=18 * scale, fill=(52, 54, 54), outline=(24, 24, 24), width=2 * scale)

    screen_box = (bezel, bezel, bezel + screen.width, bezel + screen.height)
    draw.rectangle(screen_box, fill=(240, 238, 225), outline=(18, 18, 18), width=2 * scale)
    canvas.paste(screen, (screen_box[0], screen_box[1]))
    return canvas


DEFAULT_PREVIEW_CITY = "munich"
PREVIEW_CITIES = {
    "frankfurt-am-main": {
        "label": "Frankfurt am Main",
        "stops": {
            "Konstablerwache": [("U4", "Enkheim", 6), ("12", "Schwanheim", 9)],
            "Hauptbahnhof": [("S5", "Friedrichsdorf", 7), ("U4", "Bockenheimer Warte", 11)],
            "Hauptwache": [("U8", "Riedberg", 8), ("S8", "Hanau Hbf", 12)],
        },
    },
    "munich": {
        "label": "Munich",
        "stops": {
            "": [
                ("U2", "Messestadt Ost", 3), ("U2", "Feldmoching", 8),
                ("19", "Pasing Bf.", 12), ("54", "Münchner Freiheit", 18),
                ("S8", "Flughafen München", 24), ("X30", "Harras", 29),
            ],
        },
    },
}

PREVIEW_WEATHER = {
    "clear": ({
        "temp": 19.8, "feels": 20.1, "code": 2, "wind": 11.6,
        "forecast": {
            "temperature": [19.8, 20.6, 21.5, 22.3, 22.9, 23.2, 22.8, 22.0, 21.1, 20.3, 19.6, 19.0, 18.5],
            "precipitation": [0.0] * FORECAST_HOURS,
        },
    }, None),
    "rain-soon": ({
        "temp": 13.1, "feels": 11.9, "code": 3, "wind": 23.7,
        "forecast": {
            "temperature": [13.1, 12.8, 12.5, 12.3, 12.0, 12.2, 12.7, 13.3, 13.8, 14.0, 13.7, 13.2, 12.6],
            "precipitation": [0.4, 1.0, 1.8, 2.1, 1.4, 0.9, 0.3, 0.1, 0.0, 0.0, 0.0, 0.1, 0.0],
        },
    }, 18),
    "weather-error": (None, None),
}


def preview_city_choices_help():
    return ", ".join(f"{city['label']} ({slug})" for slug, city in PREVIEW_CITIES.items())


def normalize_preview_city(value):
    normalized = value.strip().lower().replace("_", "-")
    aliases = {
        slug: slug
        for slug in PREVIEW_CITIES
    }
    aliases.update(
        {
            city["label"].strip().lower(): slug
            for slug, city in PREVIEW_CITIES.items()
        }
    )
    aliases["frankfurt"] = "frankfurt-am-main"
    return aliases.get(normalized)


def generate_previews(output_dir, scale=2, city_slug=DEFAULT_PREVIEW_CITY):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    now_ts = datetime(2026, 2, 18, 7, 42).timestamp()
    city = PREVIEW_CITIES[city_slug]

    boards = [
        DepartureBoard(stop, 0, [
            {"line": line, "destination": dest, "at": now_ts + offset * 60}
            for line, dest, offset in rows
        ])
        for stop, rows in city["stops"].items()
    ]
    written = []
    for name, (weather, minutes) in PREVIEW_WEATHER.items():
        rain_start = None if minutes is None else now_ts + 60 * minutes
        frame = Image.new("1", (W, H), 255)
        if rain_start is not None:
            weather = dict(weather, minutely_15={"time": [rain_start + 900], "snowfall": [0]})
        draw_dashboard(frame, weather, rain_start, not weather, boards, now_ts)
        panel_path = output_dir / f"{name}-panel.png"
        screen_path = output_dir / f"{name}-screen.png"
        frame.save(panel_path)
        simulate_screen(frame, scale=scale).save(screen_path)
        written.extend([panel_path, screen_path])

    frame = Image.new("1", (W, H), 255)
    draw_dashboard(frame, PREVIEW_WEATHER["clear"][0], None, False, boards, now_ts,
                   [Estimate("Werk Nord", 24), Estimate("Büro Süd", 17)])
    path = output_dir / "commute-panel.png"
    frame.save(path)
    written.append(path)
    return written


PROGRESS_BOX = (368, 468, 432, 479)


def minute_frame(base, stamp):
    """Four dots count the minutes since the last five-minute phrase."""
    frame = base.copy()
    frame.paste(255, PROGRESS_BOX)
    draw = ImageDraw.Draw(frame)
    step = int(stamp // 60) % 5
    for i, x in enumerate((374, 391, 408, 425)):
        draw.ellipse((x - 3, 470, x + 3, 476), fill=0 if i < step else 255, outline=0)
    return frame


def update_minute(epd, previous, frame):
    box = PROGRESS_BOX
    bounds = ImageChops.difference(previous.crop(box), frame.crop(box)).getbbox()
    if bounds:
        left, top, right, bottom = bounds
        epd.display_Partial(epd.getbuffer(frame), box[0] + left, box[1] + top,
                            box[0] + right, box[1] + bottom)


def push_frame_once(epd, frame, *, full_refresh, clear=True, region=None, fast=False, keep_awake=False):
    buffer = epd.getbuffer(frame)
    if PARTIAL_REFRESH_ENABLED and not full_refresh:
        epd.display_Partial(buffer, *(region or (0, 0, W, H)))
        return

    initialize = epd.init_fast if fast else epd.init
    if initialize() not in (0, None):
        raise RuntimeError("Display initialization failed")
    try:
        if clear:
            epd.Clear()
        epd.display(buffer)
        if (PARTIAL_REFRESH_ENABLED or keep_awake) and epd.init_part() not in (0, None):
            raise RuntimeError("Partial initialization failed")
    finally:
        if not (PARTIAL_REFRESH_ENABLED or keep_awake):
            epd.sleep()


@dataclass
class Panel:
    previous: Image.Image = None
    last_full: float = 0
    partials: int = 0
    since_clear: int = 0
    fast_streak: int = 0
    fast_failed: bool = False
    clock_failed: bool = False
    cycle: int = -1

    def update(self, epd, data, pool, started):
        if not MINUTE_CLOCK:
            return self.refresh(epd, data.render(pool, started), started)

        stamp = time.time()
        cycle = int(stamp // 300)
        if self.previous is not None and cycle == self.cycle:
            if self.clock_failed:
                return True
            frame = minute_frame(self.previous, stamp)
            try:
                update_minute(epd, self.previous, frame)
                self.previous = frame
                logging.info("Minute refresh completed")
                return True
            except Exception as exc:
                logging.warning("Minute refresh failed: %s", type(exc).__name__)
                self.clock_failed = True
                self.previous = None
                frame.paste(255, PROGRESS_BOX)
                return self.refresh(epd, frame, started)

        # Wall-clock slots avoid drift and sub-second jitter in the weather cache.
        if self.cycle != cycle:
            data.next_weather = 0
        frame = data.render(pool, started)
        if not self.clock_failed:
            frame = minute_frame(frame, time.time())
        if not self.refresh(epd, frame, started):
            return False
        self.cycle = cycle
        return True

    def refresh(self, epd, frame, now):
        """Keep scheduling and ghosting counters tied to successful writes only."""
        region = difference = None
        if self.previous is not None:
            difference = ImageChops.difference(self.previous, frame)
            region = difference.getbbox()
            if region is None:
                return True

        # A minute tick confined to the clock need not trigger a content clear.
        clock_only = region and region[0] >= 20 and region[1] >= 60 and region[2] <= 320 and region[3] <= 155
        full = (
            not PARTIAL_REFRESH_ENABLED
            or self.previous is None
            or self.partials >= MAX_PARTIAL_REFRESHES
            or now - self.last_full >= FULL_REFRESH
            or (not clock_only and now - self.last_full >= CONTENT_FULL_REFRESH)
        )
        clear = self.previous is None or PARTIAL_REFRESH_ENABLED or self.since_clear >= CLEAR_EVERY
        # Distant changes (clock and arrivals) can span almost the whole
        # bounding box. Count actual changed pixels on the one-bit frame.
        fast = (
            ADAPTIVE_REFRESH and not PARTIAL_REFRESH_ENABLED and not clear
            and not self.fast_failed and self.fast_streak < 2
            and now - self.last_full < 15 * 60
            and difference is not None and W * H - difference.histogram()[0] <= W * H * 0.06
        )
        for attempt in range(DISPLAY_MAX_RETRIES + 1):
            keep_awake = MINUTE_CLOCK and not self.clock_failed
            try:
                push_frame_once(epd, frame, full_refresh=full, clear=clear, region=region,
                                fast=fast, keep_awake=keep_awake)
            except Exception as exc:
                logging.warning("Display update failed (%s): %s", attempt + 1, type(exc).__name__)
                # A partially written panel cannot be used as the basis for a diff.
                if fast:
                    self.fast_failed = True
                    fast = False
                self.previous = None
                full = clear = True
                if keep_awake:
                    self.clock_failed = True
                    frame.paste(255, PROGRESS_BOX)
                if PARTIAL_REFRESH_ENABLED or keep_awake:
                    try:
                        epd.sleep()
                    except Exception:
                        pass
                if attempt < DISPLAY_MAX_RETRIES:
                    time.sleep(DISPLAY_RECOVERY_SLEEP)
                continue

            self.previous = frame.copy()
            if full:
                self.fast_streak = self.fast_streak + 1 if fast else 0
                if not fast:
                    self.last_full = now
                self.partials = 0
                self.since_clear = 1 if clear else self.since_clear + 1
            else:
                self.partials += 1
            if ADAPTIVE_REFRESH and full:
                logging.info("Display refresh completed: %s", "fast" if fast else "clear" if clear else "quality")
            return True
        return False


@dataclass
class BoardData:
    weather: dict = None
    weather_failed: bool = False
    next_weather: float = 0
    transit_cache: dict = field(default_factory=dict)
    commutes: Commutes = field(default_factory=Commutes)

    def update_weather(self, now):
        if now < self.next_weather:
            return
        self.next_weather = now + WX_REFRESH
        try:
            self.weather = fetch_current_weather()
            self.weather_failed = False
        except Exception as exc:
            # Request exceptions often include the full URL and query parameters.
            logging.warning("Weather update failed: %s", type(exc).__name__)
            self.weather_failed = True

    def render(self, pool, now, *, include_transit=True, include_commutes=True):
        weather_job = pool.submit(self.update_weather, now)
        boards = get_departure_boards(self.transit_cache, pool) if include_transit else None
        estimates = self.commutes.update(pool, time.time(), COMMUTES, (LAT, LON), TOMTOM_API_KEY) if include_commutes else []
        weather_job.result()
        stamp = time.time()
        rain_start = None
        failed = self.weather_failed
        if self.weather:
            try:
                rain_start = rain_start_for(self.weather["minutely_15"], stamp)
            except (TypeError, ValueError):
                failed = True
        frame = Image.new("1", (W, H), 255)
        draw_dashboard(frame, self.weather, rain_start, failed, boards, stamp, estimates)
        return frame


def refresh_delay(started, success):
    if not success:
        return DISPLAY_RECOVERY_SLEEP
    if MINUTE_CLOCK:
        return 60 - time.time() % 60
    if PARTIAL_REFRESH_ENABLED:
        return max(DISPLAY_RECOVERY_SLEEP, 60 - time.time() % 60)
    # Anchor to the beginning of the cycle. Slow network or panel operations
    # consume part of this interval instead of extending each subsequent one.
    return max(DISPLAY_RECOVERY_SLEEP, started + DISPLAY_MIN_REFRESH - time.monotonic())


def main():
    require_runtime_settings()
    from waveshare_epd import epd7in5_V2

    logging.basicConfig(level=getattr(logging, LOG_LEVEL, logging.INFO), format="%(asctime)s %(levelname)s %(message)s")
    disable_raspberry_pi_status_leds()
    epd = epd7in5_V2.EPD(high_contrast=DISPLAY_HIGH_CONTRAST)
    data = BoardData()
    panel = Panel()
    next_log = time.monotonic() + STATUS_LOG_INTERVAL
    logging.info("Statusboard starting, partial=%s minute clock=%s", PARTIAL_REFRESH_ENABLED, MINUTE_CLOCK)
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            while True:
                started = time.monotonic()
                try:
                    success = panel.update(epd, data, pool, started)
                except Exception as exc:
                    logging.error("Refresh failed: %s", type(exc).__name__)
                    success = False
                if started >= next_log:
                    logging.info("Status heartbeat: display_ok=%s weather_ok=%s", success, not data.weather_failed)
                    next_log = started + STATUS_LOG_INTERVAL
                time.sleep(refresh_delay(started, success))
    except KeyboardInterrupt:
        logging.info("Stopping statusboard")
    finally:
        if PARTIAL_REFRESH_ENABLED or (MINUTE_CLOCK and not panel.clock_failed):
            try:
                epd.sleep()
            except Exception:
                pass
        else:
            epd7in5_V2.epdconfig.module_exit()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Render the e-paper statusboard.")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--snapshot", type=Path, metavar="PNG", help="Save a live weather PNG without transit details.")
    parser.add_argument("--include-commutes", action="store_true", help="Include private commute estimates in --snapshot.")
    parser.add_argument("--include-transit", action="store_true", help="Include private departures in --snapshot.")
    output.add_argument(
        "--preview",
        nargs="?",
        const=str(BASE_DIR / "previews"),
        default=None,
        metavar="DIR",
        help="Generate simulated screen PNGs in DIR and exit.",
    )
    parser.add_argument(
        "--preview-scale",
        type=int,
        default=2,
        help="Scale factor for simulated screen images.",
    )
    parser.add_argument(
        "--preview-city",
        default=DEFAULT_PREVIEW_CITY,
        metavar="CITY",
        help=f"Preview city. Available: {preview_city_choices_help()}. Default: Munich.",
    )
    parser.add_argument(
        "--disable-rpi-leds-only",
        action="store_true",
        help="Turn off Raspberry Pi status LEDs and exit.",
    )
    args = parser.parse_args(argv)
    if (args.include_transit or args.include_commutes) and args.snapshot is None:
        parser.error("Private data flags require --snapshot")
    city_slug = normalize_preview_city(args.preview_city)
    if city_slug is None:
        parser.error(f"unknown preview city {args.preview_city!r}; choose one of: {preview_city_choices_help()}")
    args.preview_city = city_slug
    return args


def cli(argv=None):
    # urllib3 debug messages include query parameters, even on successful requests.
    logging.getLogger("urllib3").setLevel(logging.ERROR)
    args = parse_args(argv)
    if args.disable_rpi_leds_only:
        logging.basicConfig(level=getattr(logging, LOG_LEVEL, logging.INFO), format="%(asctime)s %(levelname)s %(message)s")
        disable_raspberry_pi_status_leds(force=True)
        return
    if args.snapshot is not None:
        require_runtime_settings()
        with ThreadPoolExecutor(max_workers=4) as pool:
            frame = BoardData().render(pool, time.monotonic(), include_transit=args.include_transit,
                                       include_commutes=args.include_commutes)
        args.snapshot.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=args.snapshot.parent, delete=False) as out:
            try:
                frame.save(out, format="PNG")
                out.flush()
                os.replace(out.name, args.snapshot)
            finally:
                Path(out.name).unlink(missing_ok=True)
        return
    if args.preview is not None:
        written = generate_previews(args.preview, scale=args.preview_scale, city_slug=args.preview_city)
        for path in written:
            print(path)
        return
    main()


if __name__ == "__main__":
    cli()
