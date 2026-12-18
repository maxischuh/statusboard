"""Offline checks for the panel renderer and data adapters."""

from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import sys
from unittest.mock import Mock, patch

from PIL import Image

import status
import commute
import configure_traffic


class TransitTests(unittest.TestCase):
    @patch("requests.get")
    def test_rmv_uses_feed_time_sorts_and_skips_terminating_services(self, get):
        retrieved = "2026-03-04T22:57:10Z"
        get.return_value.json.return_value = {
            "meta": {"source_status": "ok"},
            "data": {
                "retrieved_at": retrieved,
                "payload": {"departures": [
                    {"line": "16", "direction": "Frankfurt (Main) Hauptbahnhof", "in_minutes": 8},
                    {"line": "47", "direction": "Frankfurt (Main) Testplatz", "in_minutes": 6},
                    {"line": "U8", "direction": "Frankfurt (Main) Riedberg", "in_minutes": 5, "delay_s": 120},
                    {"line": "U1", "direction": "Ginnheim", "in_minutes": None},
                ]},
            },
        }
        rows = status.fetch_rmv_departures("Testplatz")
        self.assertEqual(get.call_args.kwargs["params"]["station"], "Frankfurt (Main) Testplatz")
        start = datetime.fromisoformat(retrieved.replace("Z", "+00:00")).timestamp()
        self.assertEqual(rows, [
            {"line": "U8", "destination": "Riedberg", "at": start + 300},
            {"line": "16", "destination": "Hbf", "at": start + 480},
        ])
        board = status.DepartureBoard("Testplatz", 5, rows)
        self.assertEqual(board.upcoming(start), rows)
        self.assertEqual(board.upcoming(start + 60), rows[1:])
        self.assertFalse(board.upcoming(start + 600))

    @patch.object(status, "RMV_STOPS", {"A": 3, "B": 4, "C": 5})
    @patch.object(status, "MVV_HTML", "old monitor")
    @patch.object(status, "fetch_mvv_departures")
    @patch.object(status, "fetch_rmv_departures")
    @patch.object(status.time, "monotonic")
    def test_per_stop_cache_and_partial_outage(self, clock, fetch, mvv):
        cache = {}
        clock.return_value = 1
        fetch.side_effect = [[{"at": 600}], [], [], TimeoutError(), [{"at": 900}], []]
        status.get_departure_boards(cache)
        status.get_departure_boards(cache)
        self.assertEqual(fetch.call_count, 3)
        clock.return_value += status.TRANSIT_REFRESH
        with self.assertLogs(level="WARNING"):
            boards = status.get_departure_boards(cache)
        self.assertEqual([b.failed for b in boards], [True, False, False])
        self.assertEqual(boards[0].rows, [{"at": 600}])
        self.assertEqual(boards[1].rows, [{"at": 900}])
        self.assertEqual([b.walk for b in boards], [3, 4, 5])
        self.assertGreater(cache["A"]["next_attempt"], cache["B"]["next_attempt"])
        mvv.assert_not_called()

    @patch.object(status, "RMV_STOPS", {})
    @patch.object(status, "MVV_HTML", "monitor")
    @patch.object(status, "load_mvv_config", return_value={})
    @patch.object(status, "fetch_mvv_departures", return_value=[{"minutes": 4}])
    @patch.object(status.time, "time", return_value=1000)
    def test_munich_fallback(self, *_):
        board, = status.get_departure_boards({})
        self.assertEqual(board.rows[0]["at"], 1240)
        self.assertFalse(board.failed)

    @patch("requests.get")
    def test_disabled_source_is_not_an_empty_timetable(self, get):
        get.return_value.json.return_value = {"meta": {"source_status": "disabled"}}
        with self.assertRaises(RuntimeError):
            status.fetch_rmv_departures("Test")
        get.return_value.json.return_value = {"meta": {"source_status": "no_data"}}
        self.assertEqual(status.fetch_rmv_departures("Test"), [])


class PanelTests(unittest.TestCase):
    def test_badges_distinguish_modes_and_respect_feed_product(self):
        modes = {"U2": "subway", "S3": "suburban", "16": "tram", "M12": "bus",
                 "RE 50": "rail", "?": "other"}
        self.assertEqual(status.transit_mode("16", "Bus"), "bus")
        badges = set()
        for line, mode in modes.items():
            self.assertEqual(status.transit_mode(line), mode)
            image = Image.new("L", (800, 50), 255)
            with patch.object(status, "label"):
                status.draw_line_badge(status.ImageDraw.Draw(image), {"line": line}, 24, 13)
            badges.add(image.tobytes())
        self.assertEqual(len(badges), len(modes))


    def test_time_columns_and_long_german_date(self):
        image = Image.new("1", (800, 480), 255)
        draw = status.ImageDraw.Draw(image)
        date = status.de_date_local(datetime(2026, 9, 24).timestamp())
        self.assertLessEqual(status.text_width(draw, date, status.FONT_CAPTION), 308)
        for large in (True, False):
            with patch.object(status, "label") as label:
                for h, m in [(11, 11), (8, 48)]:
                    status.draw_time(draw, 100, datetime(2026, 1, 1, h, m).timestamp(), large=large)
                positions = [call.args[1:3] for call in label.call_args_list]
                self.assertEqual(len(positions), 10)
                self.assertEqual(positions[:5], positions[5:])

    def test_weather_only_shows_distinct_metrics_and_preserves_alerts(self):
        draw = status.ImageDraw.Draw(Image.new("L", (800, 480), 255))
        rain = [1] + [0] * 12
        weather = {"temp": 20, "feels": 20.2, "code": 2, "forecast": {"precipitation": rain}}

        def labels(start=None, error=None):
            with patch.object(status, "label") as render:
                status.draw_weather(draw, weather, start, error, 1000)
                return [call.args[3] for call in render.call_args_list]

        self.assertFalse(any("Gefühlt" in t or "mm" in t for t in labels()))
        weather["feels"] = 17
        rain[1] = 1.5
        weather["minutely_15"] = {"time": [1900], "snowfall": [0]}
        wet = labels(1000)
        self.assertIn("Gefühlt 17°", wet)
        self.assertIn("1,5 mm / 12 h", wet)
        self.assertIn("Regen jetzt", wet)
        self.assertIn("Wetterupdate fehlt", labels(error=True))

    def test_countdown_uses_snow_in_first_wet_interval(self):
        data = {"time": [900, 1800, 2700], "precipitation": [0, 0, 0.3], "snowfall": [0, 0, 0.1]}
        start = status.rain_start_for(data, 300)
        summary = status.precipitation_summary
        self.assertEqual(summary(data, start, 300), "Schnee in 25 Min.")
        self.assertEqual(summary(data, start, 1800), "Schnee jetzt")
        data["snowfall"] = [0.2, 0, 0]
        self.assertEqual(summary(data, start, 360), "Regen in 24 Min.")
        self.assertEqual(summary(data, None, 300), "2 Std. trocken")
        self.assertEqual(summary({}, start, 300), "Niederschlag in 25 Min.")
        with self.assertRaises(ValueError):
            status.rain_start_for({"time": [900, 8100], "precipitation": [0, 0]}, 300)

    def test_precipitation_intervals(self):
        amounts = [1] + [0] * 9
        intervals = {"time": [900 * i for i in range(10)], "precipitation": amounts}
        self.assertIsNone(status.rain_start_for(intervals, 300))
        amounts[2] = 0.1
        self.assertEqual(status.rain_start_for(intervals, 300), 900)
        amounts[1] = None
        with self.assertRaises(ValueError):
            status.rain_start_for(intervals, 300)

    @patch("requests.get", side_effect=AssertionError("Previews must be offline"))
    def test_preview_cities_and_panel_size(self, get):
        with TemporaryDirectory() as directory:
            for city in status.PREVIEW_CITIES:
                files = status.generate_previews(Path(directory) / city, scale=1, city_slug=city)
                self.assertEqual(len(files), 7)
                for path in files:
                    if path.name.endswith("-panel.png"):
                        with Image.open(path) as panel:
                            self.assertEqual(panel.mode, "1")
                            self.assertEqual(panel.size, (800, 480))
                            self.assertEqual(panel.getextrema(), (0, 255))
        get.assert_not_called()

    @patch.object(status, "PARTIAL_REFRESH_ENABLED", False)
    def test_one_bit_frame_with_missing_data_and_quality_refresh(self):
        image = Image.new("1", (800, 480), 255)
        now = datetime(2026, 12, 31, 23, 58).timestamp()
        boards = [status.DepartureBoard("Test", 5, [], True)]
        weather = {"temp": -12, "code": 71, "forecast": {"temperature": [0, None, -1, -2]}}
        status.draw_dashboard(image, weather, now, None, boards, now)
        epd = Mock()
        epd.init.return_value = 0
        status.push_frame_once(epd, image, full_refresh=False)
        self.assertEqual([call[0] for call in epd.method_calls],
                         ["getbuffer", "init", "Clear", "display", "sleep"])


@patch.object(status, "MINUTE_CLOCK", True)
@patch.object(status, "PARTIAL_REFRESH_ENABLED", False)
class MinuteTests(unittest.TestCase):
    def setUp(self):
        self.panel = status.Panel()
        self.epd = Mock()
        self.epd.init.return_value = self.epd.init_part.return_value = self.epd.init_fast.return_value = 0
        self.data = Mock()
        self.base = Image.new("1", (800, 480), 255)
        self.data.render.side_effect = lambda *_: self.base.copy()

    def tick(self, minute):
        with patch.object(status.time, "time", return_value=minute * 60):
            self.assertTrue(self.panel.update(self.epd, self.data, None, minute * 60))

    def test_only_dots_change_between_data_updates(self):
        self.tick(0)
        first = self.panel.previous.copy()
        for minute in range(1, 5):
            self.tick(minute)
            self.assertEqual(self.data.render.call_count, 1)
            self.assertEqual(self.epd.display_Partial.call_count, minute)
            x, y, right, bottom = self.epd.display_Partial.call_args.args[1:]
            cx, cy = status.MINUTE_DOTS[minute - 1]
            self.assertTrue(cx - 3 <= x < right <= cx + 4)
            self.assertTrue(cy - 3 <= y < bottom <= cy + 4)
            self.assertEqual(self.panel.previous.getpixel((cx, cy)), 0)
            unchanged = self.panel.previous.copy()
            status.clear_minute_dots(unchanged)
            self.assertEqual(unchanged.tobytes(), self.base.tobytes())
        self.tick(5)
        self.assertEqual(self.data.render.call_count, 2)
        self.assertEqual(self.epd.display.call_count, 2)
        self.assertEqual(self.epd.init_part.call_count, 2)
        self.epd.sleep.assert_not_called()
        self.assertEqual(first.tobytes(), self.panel.previous.tobytes())

    def test_minute_dots_surround_clock_without_covering_text(self):
        stamp = datetime(2026, 1, 1, 11, 55).timestamp()
        self.assertEqual(status.MINUTE_DOTS, ((16, 48), (322, 48), (322, 151), (16, 151)))
        for code in (0, 2, 61, 71, 95):
            weather = {"temp": -12, "code": code, "is_day": 1}
            status.draw_dashboard(self.base, weather, None, None, [], stamp)
            frame = status.minute_frame(self.base, stamp + 240)
            for point in status.MINUTE_DOTS:
                self.assertEqual(frame.getpixel(point), 0)
            status.clear_minute_dots(frame)
            self.assertEqual(frame.tobytes(), self.base.tobytes())

    def test_skipped_minutes_still_use_separate_corner_windows(self):
        self.tick(0)
        self.tick(3)
        calls = self.epd.display_Partial.call_args_list
        self.assertEqual(len(calls), 3)
        for call, (x, y) in zip(calls, status.MINUTE_DOTS):
            self.assertEqual(call.args[1:], (x - 3, y - 3, x + 4, y + 4))

    def test_word_clock_rollover_and_phrase_bounds(self):
        def words(h, m):
            return status.time_words(datetime(2026, 1, 1, h, m).timestamp())

        self.assertEqual(words(7, 43), ("ZWANZIG VOR", "ACHT"))
        self.assertEqual(words(23, 59), ("FÜNF VOR", "ZWÖLF"))
        self.assertEqual(words(1, 0), ("ES IST", "EIN UHR"))
        self.assertEqual(words(0, 30), ("HALB", "EINS"))
        self.assertEqual(status.word_grid(datetime(2026, 1, 1, 7, 43).timestamp()),
                         ("ZWANZIG    ", "    VOR    ", "       ACHT"))
        for h in range(12):
            for m in range(0, 60, 5):
                grid = status.word_grid(datetime(2026, 1, 1, h, m).timestamp())
                self.assertEqual([len(row) for row in grid], [11, 11, 11])
                prefix, hour = words(h, m)
                expected = f"{prefix} {hour}"
                if m == 30:
                    expected = "ES IST " + expected
                self.assertEqual(" ".join(row.strip() for row in grid), expected)

    def test_partial_failure_recovers_without_extra_data_fetch(self):
        self.tick(0)
        self.epd.display_Partial.side_effect = TimeoutError()
        with self.assertLogs(level="WARNING"):
            self.tick(1)
        self.tick(2)
        self.assertEqual(self.data.render.call_count, 1)
        self.assertEqual(self.epd.Clear.call_count, 2)
        self.assertEqual(self.epd.display_Partial.call_count, 1)
        self.epd.sleep.assert_called_once()
        self.assertEqual(self.panel.previous.getextrema(), (255, 255))

    def test_minute_alignment(self):
        with patch.object(status.time, "time", return_value=118.75):
            self.assertEqual(status.refresh_delay(0, True), 1.25)


@patch.object(status, "MINUTE_CLOCK", False)
class RefreshTests(unittest.TestCase):
    def setUp(self):
        self.epd = Mock()
        self.epd.init.return_value = self.epd.init_part.return_value = 0
        self.epd.init_fast.return_value = 0
        self.frame = Image.new("1", (800, 480), 255)
        self.panel = status.Panel()

    @patch.object(status, "PARTIAL_REFRESH_ENABLED", False)
    @patch.object(status, "CLEAR_EVERY", 6)
    def test_quality_mode_hour_and_duplicate(self):
        for i in range(12):
            self.frame.putpixel((i, 42), 0)
            self.assertTrue(self.panel.refresh(self.epd, self.frame, i * 300))
        self.panel.refresh(self.epd, self.frame.copy(), 3600)
        self.assertEqual(self.epd.display.call_count, 12)
        self.assertEqual(self.epd.sleep.call_count, 12)
        self.assertEqual(self.epd.Clear.call_count, 2)
        self.epd.display_Partial.assert_not_called()

    @patch.object(status, "PARTIAL_REFRESH_ENABLED", True)
    @patch.object(status, "MAX_PARTIAL_REFRESHES", 1)
    @patch.object(status, "FULL_REFRESH", 600)
    def test_changed_window_and_partial_limit(self):
        self.panel.refresh(self.epd, self.frame, 10)
        self.frame.putpixel((65, 87), 0)
        self.frame.putpixel((100, 91), 0)
        self.panel.refresh(self.epd, self.frame, 70)
        self.epd.display_Partial.assert_called_once_with(self.epd.getbuffer.return_value, 65, 87, 101, 92)
        self.frame.putpixel((103, 87), 0)
        self.panel.refresh(self.epd, self.frame, 130)
        self.assertEqual(self.epd.display.call_count, 2)
        self.assertEqual(self.panel.partials, 0)

    @patch.object(status, "PARTIAL_REFRESH_ENABLED", False)
    @patch.object(status.time, "sleep")
    def test_failed_transfer_retries_with_clean_frame(self, sleep):
        self.panel.refresh(self.epd, self.frame, 50)
        self.frame.putpixel((11, 55), 0)
        self.epd.display.side_effect = [OSError(), None]
        with self.assertLogs(level="WARNING"):
            self.assertTrue(self.panel.refresh(self.epd, self.frame, 350))
        self.assertEqual(self.epd.Clear.call_count, 2)
        self.assertEqual(self.epd.sleep.call_count, 3)
        self.assertEqual(self.panel.since_clear, 1)
        sleep.assert_called_once_with(status.DISPLAY_RECOVERY_SLEEP)

    @patch.object(status, "PARTIAL_REFRESH_ENABLED", False)
    @patch.object(status, "DISPLAY_MIN_REFRESH", 300)
    @patch.object(status.time, "monotonic", return_value=122.5)
    def test_refresh_interval_includes_processing_time(self, clock):
        self.assertEqual(status.refresh_delay(100, True), 277.5)
        self.assertEqual(status.refresh_delay(100, False), status.DISPLAY_RECOVERY_SLEEP)
        clock.return_value = 450
        self.assertGreater(status.refresh_delay(100, True), 0)

    @patch.object(status, "ADAPTIVE_REFRESH", True)
    @patch.object(status, "PARTIAL_REFRESH_ENABLED", False)
    @patch.object(status, "CLEAR_EVERY", 12)
    def test_adaptive_hour_and_large_changes(self):
        for i in range(12):
            self.frame.putpixel((20 + i, 80), 0)
            self.frame.putpixel((778 - i, 450), 0)
            self.panel.refresh(self.epd, self.frame, i * 300)
            self.panel.refresh(self.epd, self.frame.copy(), i * 300 + 1)
        self.assertEqual(self.epd.init_fast.call_count, 8)
        self.assertEqual(self.epd.init.call_count, 4)
        self.assertEqual(self.epd.Clear.call_count, 1)
        self.assertEqual(self.epd.sleep.call_count, 12)
        self.frame.putpixel((88, 88), 0)
        self.panel.refresh(self.epd, self.frame, 3600)
        self.assertEqual(self.epd.Clear.call_count, 2)
        self.frame.paste(0, (0, 0, 800, 100))
        self.panel.refresh(self.epd, self.frame, 3900)
        self.assertEqual(self.epd.init.call_count, 6)
        self.frame.putpixel((91, 188), 0)
        self.panel.refresh(self.epd, self.frame, 4800)
        self.assertEqual(self.epd.init.call_count, 7)

    @patch.object(status, "ADAPTIVE_REFRESH", True)
    @patch.object(status, "PARTIAL_REFRESH_ENABLED", False)
    @patch.object(status, "CLEAR_EVERY", 12)
    @patch.object(status.time, "sleep")
    def test_fast_failure_disables_fast_and_cleans_panel(self, sleep):
        self.epd.init_fast.return_value = -1
        self.panel.refresh(self.epd, self.frame, 0)
        self.frame.putpixel((12, 12), 0)
        with self.assertLogs(level="WARNING"):
            self.assertTrue(self.panel.refresh(self.epd, self.frame, 300))
        self.frame.putpixel((13, 12), 0)
        self.assertTrue(self.panel.refresh(self.epd, self.frame, 600))
        self.epd.init_fast.assert_called_once()
        self.assertEqual(self.epd.init.call_count, 3)
        self.assertEqual(self.epd.Clear.call_count, 2)

    def test_driver_scanline_offsets_and_timeout(self):
        path = status.LIB_DIR / "waveshare_epd" / "epd7in5_V2.py"
        spec = importlib.util.spec_from_file_location("mock_driver.epd", path)
        driver = importlib.util.module_from_spec(spec)
        package = Mock()
        with patch.dict(sys.modules, {"mock_driver": package}):
            spec.loader.exec_module(driver)
        self.epd.width = 800
        self.epd.height = 480
        raw = bytes(i % 256 for i in range(48000))
        driver.EPD.display_Partial(self.epd, raw, 9, 1, 21, 3)
        expected = bytes(255 - raw[i] for i in [101, 102, 201, 202])
        self.epd.send_data2.assert_called_once_with(expected)
        package.epdconfig.digital_read.return_value = 0
        with patch.object(driver.time, "monotonic", side_effect=[0, 61]):
            with self.assertRaises(TimeoutError):
                driver.EPD.ReadBusy(self.epd)


class CommuteTests(unittest.TestCase):
    def setUp(self):
        # Offline tests must never load a key from the device running them.
        keys = patch("commute.device_key", return_value="")
        self.addCleanup(keys.stop)
        keys.start()

        state = TemporaryDirectory()
        self.addCleanup(state.cleanup)
        usage = patch("commute.usage_path", return_value=Path(state.name) / "usage.db")
        self.addCleanup(usage.stop)
        usage.start()

    @patch("commute.traffic_minutes", return_value=27)
    def test_schedule_and_cached_arrival(self, query):
        cache = status.Commutes()
        routes = {label: {"minutes": 12, "destination": (51, 13)} for label in ("A", "B")}
        with ThreadPoolExecutor(max_workers=2) as pool:
            def render(day, hour, minute):
                stamp = datetime(2026, 12, day, hour, minute).timestamp()
                return cache.update(pool, stamp, routes, (51, 12), "test")[0]

            render(14, 4, 30)
            render(14, 4, 55)
            self.assertEqual(query.call_count, 2)
            render(14, 5, 0)
            render(14, 5, 5)
            self.assertEqual(query.call_count, 6)
            render(14, 9, 55)
            estimate = render(14, 10, 0)
            cached = render(14, 10, 25)
            self.assertEqual(estimate.checked_at, cached.checked_at)
            self.assertEqual(query.call_count, 10)
            render(14, 10, 30)
            render(19, 7, 0)
            render(19, 7, 5)
            self.assertEqual(query.call_count, 14)

    def test_monthly_schedule_stays_below_limit(self):
        for month in range(1, 13):
            start = int(datetime(2026, month, 1).timestamp())
            stop = int(datetime(2026 + month // 12, month % 12 + 1, 1).timestamp())
            slots = {commute.traffic_slot(t) for t in range(start, stop, 300)}
            self.assertLessEqual(len(slots) * 2, 5280)
            self.assertLess(len(slots) * 2, commute.REQUEST_LIMIT)

    @patch("commute.REQUEST_LIMIT", 3)
    def test_concurrent_reservations_cannot_exceed_budget(self):
        def attempt(_):
            try:
                commute.reserve_request()
                return 1
            except commute.TrafficLimitReached:
                return 0
        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(sum(pool.map(attempt, range(16))), 3)

    @patch("commute.REQUEST_LIMIT", 1)
    @patch("requests.get", side_effect=TimeoutError())
    def test_failed_calls_count_across_restarts_until_expiry(self, get):
        args = ((51, 13), (51, 14), "demo")
        with patch("commute.time.time", return_value=60):
            with self.assertRaises(TimeoutError):
                commute.traffic_minutes(*args)
        with patch("commute.time.time", return_value=31 * 86400):
            with self.assertRaises(commute.TrafficLimitReached):
                commute.traffic_minutes(*args)
        get.assert_called_once()
        with patch("commute.time.time", return_value=31 * 86400 + 3600):
            commute.reserve_request()

    @patch("requests.get")
    def test_unavailable_counter_falls_back_without_request(self, get):
        commute.usage_path().write_bytes(b"invalid database")
        routes = {"Office": {"minutes": 23, "destination": (51, 13)}}
        with ThreadPoolExecutor(max_workers=1) as pool, self.assertLogs(level="WARNING"):
            item, = status.Commutes().update(pool, 0, routes, (51, 12), "test")
        get.assert_not_called()
        self.assertEqual((item.minutes, item.traffic), (23, False))

    def test_vehicle_hours_use_arrival_time(self):
        gate = status.Estimate("Office", 15, weekday_hours=(7, 19))
        for day, hour, minute, closed in [(14, 6, 45, False), (14, 18, 45, True),
                                          (14, 18, 44, False), (19, 10, 0, True)]:
            now = datetime(2026, 12, day, hour, minute).timestamp()
            self.assertEqual(gate.outside_hours(now), closed)
        with self.assertRaises(ValueError):
            status.check_routes({"Test": {"minutes": 7, "weekday_hours": (19, 7)}})

    @patch.object(status, "require_runtime_settings")
    @patch.object(status, "COMMUTES", {"A": {"destination": (51, 13)}, "B": {"destination": (52, 14)}})
    @patch("configure_traffic.sys.stdin.isatty", return_value=True)
    @patch("configure_traffic.getpass.getpass", return_value="demo-secret")
    @patch("configure_traffic.traffic_minutes")
    @patch("builtins.print")
    def test_key_verified_before_replacing_and_never_echoed(self, output, query, *_):
        with TemporaryDirectory() as root:
            key = Path(root) / "config" / "test.key"
            with patch("configure_traffic.traffic_key_path", return_value=key):
                query.side_effect = [20, TimeoutError("demo-secret")]
                with self.assertRaises(SystemExit) as failure:
                    configure_traffic.main()
                self.assertNotIn("demo-secret", str(failure.exception))
                self.assertFalse(key.exists())
                query.side_effect = [20, 33]
                configure_traffic.main()
                self.assertEqual(key.read_text().strip(), "demo-secret")
                self.assertEqual(key.stat().st_mode & 0o777, 0o600)
                self.assertNotIn("demo-secret", str(output.call_args_list))

    @patch("requests.get", side_effect=AssertionError("must be offline"))
    def test_baseline_rolls_over_at_midnight(self, get):
        routes = {"Office": {"minutes": 17, "destination": (51, 13)}}
        now = datetime(2026, 12, 31, 23, 55).timestamp()
        with ThreadPoolExecutor(max_workers=2) as pool:
            estimate, = status.Commutes().update(pool, 0, routes, (51, 12), "")
        self.assertFalse(estimate.traffic)
        self.assertEqual(datetime.fromtimestamp(estimate.arrival(now)), datetime(2027, 1, 1, 0, 12))
        get.assert_not_called()

    def test_private_configuration_validation(self):
        for invalid in [{"X": {"minutes": 0}}, {"X": {"minutes": 5, "destination": (91, 0)}},
                        {"A": {}, "B": {}, "C": {}}]:
            with self.assertRaises(ValueError):
                status.check_routes(invalid)

    @patch("requests.get")
    def test_traffic_rounding_independent_fallback_and_cache(self, get):
        routes = {
            "Private A": {"minutes": 23, "destination": (51, 13)},
            "Private B": {"minutes": 42, "destination": (52, 14)},
        }
        def response(url, **kwargs):
            if "52.00000" in url:
                raise TimeoutError("secret-query")
            result = Mock()
            result.json.return_value = {"routes": [{"summary": {"travelTimeInSeconds": 721}}]}
            return result
        get.side_effect = response
        cache = status.Commutes()
        with ThreadPoolExecutor(max_workers=2) as pool:
            with self.assertLogs(level="WARNING") as logs:
                estimates = cache.update(pool, 1, routes, (51.123456, 13.123456), "test-key")
            self.assertEqual(cache.update(pool, 300, routes, (51, 13), "test-key"), estimates)
        self.assertEqual([(e.minutes, e.traffic) for e in estimates], [(13, True), (42, False)])
        self.assertEqual(get.call_count, 2)
        self.assertNotIn("secret-query", str(logs.output))
        for call in get.call_args_list:
            self.assertIn("51.123,13.123:", call.args[0])
            self.assertNotIn("Private", str(call))

    @patch.object(status, "require_runtime_settings")
    @patch.object(status, "fetch_current_weather", return_value=None)
    @patch.object(status, "get_departure_boards", return_value=[])
    @patch.object(status.Commutes, "update", return_value=[])
    def test_transit_snapshot_does_not_opt_in_to_commutes(self, update, *_):
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "panel.png")
            status.cli(["--snapshot", path, "--include-transit"])
            update.assert_not_called()
            status.cli(["--snapshot", path, "--include-commutes"])
            update.assert_called_once()


class PrivacyTests(unittest.TestCase):
    @patch.object(status, "COMMUTES", {})
    @patch.object(status, "RMV_STOPS", {"private-stop": 5})
    @patch("requests.get", side_effect=TimeoutError("secret-coordinates?station=private-stop"))
    def test_failures_hide_request_parameters(self, get):
        with self.assertLogs(level="WARNING") as logs:
            with ThreadPoolExecutor(max_workers=4) as pool:
                status.BoardData().render(pool, 1)
        self.assertEqual(get.call_count, 2)
        output = " ".join(logs.output)
        self.assertIn("TimeoutError", output)
        self.assertNotIn("secret-coordinates", output)
        self.assertNotIn("private-stop", output)

    @patch.object(status, "require_runtime_settings")
    @patch.object(status, "get_departure_boards")
    @patch("requests.get")
    def test_snapshot_uses_one_weather_request_and_no_transit(self, get, boards, settings):
        get.return_value.json.return_value = {"current": {"temperature_2m": 10}}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.png"
            status.cli(["--snapshot", str(path)])
            self.assertEqual(path.stat().st_mode & 0o077, 0)
            with Image.open(path) as panel:
                self.assertEqual(panel.mode, "1")
                self.assertEqual(panel.size, (800, 480))
        boards.assert_not_called()
        get.assert_called_once()
        params = get.call_args.kwargs["params"]
        self.assertTrue({"current", "hourly", "minutely_15"}.issubset(params))
        self.assertIn("snowfall", params["minutely_15"])
        self.assertNotIn("station", params)


if __name__ == "__main__":
    unittest.main()
