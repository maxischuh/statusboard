"""Install a verified traffic key on the device without exposing it in shell history."""

import getpass
import logging
import os
from pathlib import Path
import sys
import tempfile
import warnings

from commute import TrafficLimitReached, traffic_minutes, traffic_key_path


def save_key(path, key):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as target:
        temp = Path(target.name)
        try:
            target.write(key + "\n")
            target.flush()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def main():
    import status

    status.require_runtime_settings()
    destinations = [r["destination"] for r in status.COMMUTES.values() if "destination" in r]
    if not destinations:
        raise SystemExit("Set up at least one route with a destination first.")
    if not sys.stdin.isatty():
        raise SystemExit("Use an interactive terminal (ssh -t) for private entry.")
    logging.getLogger("urllib3").setLevel(logging.ERROR)
    print("Testing the configured routes will send their rounded origin and destinations to TomTom.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        key = getpass.getpass("TomTom Routing key (hidden): ").strip()
    if not key:
        raise SystemExit("No key entered. Settings unchanged.")
    for i, destination in enumerate(destinations, 1):
        try:
            traffic_minutes((status.LAT, status.LON), destination, key)
        except TrafficLimitReached:
            raise SystemExit("Local traffic request limit reached. Key unchanged.") from None
        except Exception as exc:
            code = getattr(getattr(exc, "response", None), "status_code", None)
            reason = f"HTTP {code}" if code else type(exc).__name__
            raise SystemExit(f"Route {i} failed ({reason}). Key not saved.") from None
    save_key(traffic_key_path(), key)
    print(f"Verified {len(destinations)} routes. Saved the key privately. Live estimates start on the next refresh.")


if __name__ == "__main__":
    main()
