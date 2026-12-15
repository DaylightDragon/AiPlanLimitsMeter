"""Defensive parsing tests: a weird or malicious server response must not crash or mislead the app."""

from __future__ import annotations

import json
import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from opencode_limits_meter import api, pricing  # noqa: E402
from opencode_limits_meter.formatting import fmt_num  # noqa: E402
from opencode_limits_meter.localdb import DayUsage  # noqa: E402
from opencode_limits_meter.sync import (  # noqa: E402
    MAX_SYNC_DEVICES,
    SyncError,
    _parse_sync_response,
    sync_push,
)
from opencode_limits_meter.tracker import (  # noqa: E402
    _build_sync_view,
    _clean_text,
    _parse_device_days,
    _safe_timestamp,
)


class SyncResponseTests(unittest.TestCase):
    def test_rejects_non_dict_and_missing_devices(self):
        with self.assertRaises(SyncError):
            _parse_sync_response("[]")
        with self.assertRaises(SyncError):
            _parse_sync_response('{"devices": []}')
        with self.assertRaises(SyncError):
            _parse_sync_response("not json")

    def test_rejects_nan_and_infinity(self):
        with self.assertRaises(SyncError):
            _parse_sync_response('{"devices": {"pc": {"days": {"2026-12-15": NaN}}}}')
        with self.assertRaises(SyncError):
            _parse_sync_response('{"devices": {"pc": {"days": {"2026-12-15": Infinity}}}}')

    def test_skips_invalid_device_entries(self):
        raw = json.dumps(
            {
                "devices": {
                    "good": {"name": "PC", "days": {}},
                    "bad id with spaces": {"name": "x"},
                    "nondict": "oops",
                    "x" * 100: {"name": "long id"},
                }
            }
        )
        parsed = _parse_sync_response(raw)
        self.assertEqual(list(parsed.keys()), ["good"])

    def test_rejects_too_many_devices(self):
        devices = {f"dev{i}": {} for i in range(MAX_SYNC_DEVICES + 1)}
        with self.assertRaises(SyncError):
            _parse_sync_response(json.dumps({"devices": devices}))

    def test_rejects_oversized_response(self):
        with self.assertRaises(SyncError):
            _parse_sync_response(b"{" + b" " * (600 * 1024) + b"}")

    def test_url_must_be_https_except_localhost(self):
        with self.assertRaises(SyncError):
            sync_push("http://example.com/api/sync", "token", {"device": "x", "days": {}})
        with self.assertRaises(SyncError):
            sync_push("file:///etc/passwd", "token", {"device": "x", "days": {}})


class TrackerSanitizingTests(unittest.TestCase):
    def test_device_days_clamped_and_limited(self):
        many = {f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}": 1.0 for i in range(200)}
        many.update({"2026-12-15": float("inf"), "2026-12-14": float("nan"), "2026-12-13": 1e9,
                     "2026-12-12": -5, "2026-12-11": 2.5, "bad": 99})
        days = _parse_device_days({"days": many})
        self.assertLessEqual(len(days), 64)
        self.assertEqual(days.get("2026-12-11", 2.5), 2.5)
        for value in days.values():
            self.assertGreaterEqual(value, 0.0)
            self.assertLessEqual(value, 100.0)
        self.assertEqual(_parse_device_days({"days": {"2026-12-15": "Infinity"}}).get("2026-12-15"), 0.0)

    def test_device_name_and_bad_timestamps(self):
        self.assertEqual(_clean_text("Evil\x1b[31m\n<b>x</b>\x00", "fallback"), "Evil [31m <b>x</b>")
        self.assertIsNone(_safe_timestamp(1e300))
        self.assertIsNone(_safe_timestamp(-1))
        self.assertIsNone(_safe_timestamp("NaN"))
        self.assertIsNotNone(_safe_timestamp(1797355276943))

    def test_build_sync_view_survives_malicious_payload(self):
        own_map = {"2026-12-15": 1.0}
        full_history = [DayUsage(date(2026, 12, 15), 1.0, 2)]
        payloads = {
            "me": {"device": "me", "name": "Fedora", "updated": 1, "days": {}},
            "evil": {
                "device": "evil",
                "name": "<img src='file:///etc/passwd'>\x1b]0;pwn\x07\n",
                "updated": 1e300,
                "days": {"2026-12-15": 1e308, "2026-12-14": -1, "2026-12-13": "NaN", "junk": 50},
            },
            "other": {"device": "other", "name": "Win", "updated": 1797355276943, "days": {"2026-12-15": 0.5}},
        }
        history, total, devices = _build_sync_view(
            payloads, "me", "2026-12-15", own_map, "Fedora", full_history, None
        )
        self.assertAlmostEqual(total, 100.0)  # clamped: 1.0 + 100 (evil clamped) + 0.5 -> 100
        self.assertEqual(history[0].percent, 100.0)
        self.assertEqual(len(devices), 3)
        evil = [d for d in devices if d.device_id == "evil"][0]
        self.assertNotIn("\n", evil.name)
        self.assertNotIn("\x1b", evil.name)
        self.assertIsNone(evil.updated)
        for d in devices:
            self.assertLessEqual(len(d.name), 80)

    def test_build_sync_view_caps_many_devices(self):
        payloads = {"me": {"device": "me", "days": {}}}
        for i in range(200):
            payloads[f"d{i}"] = {"device": f"d{i}", "name": f"Dev {i}", "days": {"2026-12-15": 0.1}}
        _, total, devices = _build_sync_view(
            payloads, "me", "2026-12-15", {"2026-12-15": 0.0}, "Fedora",
            [DayUsage(date(2026, 12, 15), 0.0)], None
        )
        self.assertLessEqual(len(devices), 65)
        self.assertLessEqual(total, 100.0)


class OtherSourceHardeningTests(unittest.TestCase):
    def test_fmt_num_non_finite(self):
        self.assertEqual(fmt_num(float("nan")), "—")
        self.assertEqual(fmt_num(float("inf")), "—")
        self.assertEqual(fmt_num(None), "—")

    def test_meter_percent_sanitized(self):
        meter = api._parse_meter({"percent": float("nan"), "status": "ok", "resetsAt": None}, "rolling")
        self.assertEqual(meter.percent, 0.0)
        meter = api._parse_meter({"percent": 1e9, "status": "ok\x1b[31m", "resetsAt": None}, "rolling")
        self.assertEqual(meter.percent, 100.0)
        self.assertNotIn("\x1b", meter.status)

    def test_pricing_rejects_bad_numbers(self):
        model = {
            "id": "bad",
            "cost": {
                "text": {
                    "input": {"price": float("nan"), "cache": {"read": float("inf")}},
                    "output": {"price": float("inf")},
                },
                "multipliers": [{"when": {"utc_days": {"in": ["mon"]}}, "factor": float("nan")}],
            },
            "go": {"monthly_usage": {"go": float("nan")}},
        }
        usd, pct = pricing.compute_usage(model, {"input": 1, "output": 1}, ts=0)
        self.assertEqual((usd, pct), (0.0, 0.0))
        model["go"]["monthly_usage"]["go"] = 100
        model["cost"]["multipliers"][0]["factor"] = float("inf")
        model["cost"]["text"]["input"]["price"] = 1.0
        model["cost"]["text"]["output"]["price"] = 2.0
        usd, pct = pricing.compute_usage(model, {"input": 1_000_000, "output": 1_000_000}, ts=1797200000)
        self.assertTrue(usd >= 0 and usd < 1e6)
        self.assertTrue(0 <= pct <= 100)


if __name__ == "__main__":
    unittest.main()
