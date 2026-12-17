"""Private, leave-now driving estimates with optional traffic updates."""

import logging
import math
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


REQUEST_LIMIT = 5400
WINDOW_HOURS = 31 * 24


def traffic_slot(timestamp):
    """Use one slot per local half hour, or five minutes on weekday mornings."""
    local = datetime.fromtimestamp(timestamp)
    interval = 5 if local.weekday() < 5 and 5 <= local.hour < 10 else 30
    # Subtract elapsed wall minutes from the epoch so repeated DST hours stay distinct.
    return int(timestamp) - (local.minute % interval) * 60 - local.second


def usage_path():
    return Path.home() / ".local" / "state" / "statusboard" / "routing.sqlite3"


class TrafficLimitReached(Exception):
    pass


def reserve_request():
    """Commit before network I/O, including failed attempts and key checks."""
    path = usage_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        # Serialize the two workers, service restarts and manual CLI processes.
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS usage (hour INTEGER PRIMARY KEY, attempts INTEGER NOT NULL)")
        hour = int(time.time() // 3600)
        # Keep the entire hour straddling the cutoff to avoid undercounting.
        db.execute("DELETE FROM usage WHERE hour < ?", (hour - WINDOW_HOURS,))
        used, = db.execute("SELECT COALESCE(SUM(attempts), 0) FROM usage").fetchone()
        if used >= REQUEST_LIMIT:
            raise TrafficLimitReached()
        db.execute("INSERT INTO usage VALUES (?, 1) ON CONFLICT(hour) DO UPDATE SET attempts = attempts + 1",
                   (hour,))


@dataclass(frozen=True)
class Estimate:
    label: str
    minutes: int
    traffic: bool = False
    weekday_hours: tuple = ()
    checked_at: float = 0

    def outside_hours(self, now):
        if not self.weekday_hours:
            return False
        arrival = datetime.fromtimestamp(self.arrival(now))
        start, end = self.weekday_hours
        return arrival.weekday() >= 5 or not start <= arrival.hour < end

    def arrival(self, now):
        return now + self.minutes * 60


def check_routes(routes):
    if not isinstance(routes, dict) or len(routes) > 2:
        raise ValueError
    for name, route in routes.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(route, dict):
            raise ValueError
        if type(route.get("minutes")) is not int or not 1 <= route["minutes"] <= 1440:
            raise ValueError
        if "weekday_hours" in route:
            start, end = route["weekday_hours"]
            if type(start) is not int or type(end) is not int or not 0 <= start < end <= 24:
                raise ValueError
        if "destination" in route:
            lat, lon = route["destination"]
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError


def traffic_key_path():
    return Path.home() / ".config" / "statusboard" / "tomtom.key"


def device_key():
    try:
        return traffic_key_path().read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError):
        logging.warning("Cannot read the private traffic key")
        return ""


def traffic_minutes(origin, destination, key):
    import requests

    # Limit precision before constructing the URL. Labels never leave the device.
    start = f"{origin[0]:.3f},{origin[1]:.3f}"
    end = f"{destination[0]:.5f},{destination[1]:.5f}"
    reserve_request()
    response = requests.get(
        f"https://api.tomtom.com/routing/1/calculateRoute/{start}:{end}/json",
        params={"key": key, "travelMode": "car", "departAt": "now",
                "traffic": "true", "routeRepresentation": "summaryOnly"},
        timeout=8,
        allow_redirects=False,
    )
    response.raise_for_status()
    seconds = response.json()["routes"][0]["summary"]["travelTimeInSeconds"]
    if not 0 < seconds <= 86400:
        raise ValueError("Invalid journey duration")
    return math.ceil(seconds / 60)


class Commutes:
    """Only contact the optional provider when explicitly configured."""

    def __init__(self):
        self.estimates = []
        self.last_slot = None

    def update(self, pool, now, routes, origin, key):
        slot = traffic_slot(now)
        if slot == self.last_slot:
            return self.estimates
        self.last_slot = slot
        if routes:
            key = device_key() or key
        jobs = {
            label: pool.submit(traffic_minutes, origin, route["destination"], key)
            for label, route in routes.items() if key and "destination" in route
        }
        estimates = []
        for label, route in routes.items():
            hours = route.get("weekday_hours", ())
            if label in jobs:
                try:
                    estimates.append(Estimate(label, jobs[label].result(), traffic=True,
                                              weekday_hours=hours, checked_at=now))
                    continue
                except Exception as exc:
                    logging.warning("Commute update failed: %s", type(exc).__name__)
            estimates.append(Estimate(label, route["minutes"], weekday_hours=hours))
        self.estimates = estimates
        return estimates
