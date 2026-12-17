"""Private, leave-now driving estimates with optional traffic updates."""

import logging
import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


@dataclass(frozen=True)
class Estimate:
    label: str
    minutes: int
    traffic: bool = False
    weekday_hours: tuple = ()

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
        self.next_update = 0

    def update(self, pool, now, routes, origin, key):
        if now < self.next_update:
            return self.estimates
        self.next_update = now + 5 * 60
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
                    estimates.append(Estimate(label, jobs[label].result(), traffic=True, weekday_hours=hours))
                    continue
                except Exception as exc:
                    logging.warning("Commute update failed: %s", type(exc).__name__)
            estimates.append(Estimate(label, route["minutes"], weekday_hours=hours))
        self.estimates = estimates
        return estimates
