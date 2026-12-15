"""Tests for snapshot-based today estimation and config round-trip."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from datetime import date, datetime  # noqa: E402

from opencode_limits_meter.config import Config  # noqa: E402
from opencode_limits_meter.daytime import day_start_timestamp, shifted_date  # noqa: E402
from opencode_limits_meter.localdb import DayUsage  # noqa: E402
from opencode_limits_meter.tracker import _build_sync_view, estimate_today_from_snapshots  # noqa: E402


def snap(t, rp=0, rr=None, mp=0, mr="2027-01-01T00:00:00Z"):
    return {"t": t, "rp": rp, "rr": rr, "wp": 0, "wr": None, "mp": mp, "mr": mr}


class SnapshotEstimateTests(unittest.TestCase):
    def test_rolling_deltas_within_and_across_windows(self):
        day_start = 1_000_000.0
        rr1 = "2026-12-15T20:00:00Z"
        rr2 = "2026-12-16T01:00:00Z"
        snaps = [
            snap(day_start - 600, rp=10, rr=rr1, mp=20),
            snap(day_start + 600, rp=15, rr=rr1, mp=20),  # +5% rolling = +1.0% monthly
            snap(day_start + 1200, rp=30, rr=rr1, mp=20),  # +15% rolling = +3.0% monthly
            snap(day_start + 1800, rp=4, rr=rr2, mp=20),  # new window: +4% rolling = +0.8% monthly
        ]
        est = estimate_today_from_snapshots(snaps, day_start)
        self.assertAlmostEqual(est, (5 + 15 + 4) * 0.2, places=9)

    def test_monthly_delta_used_when_sparse(self):
        day_start = 1_000_000.0
        snaps = [
            snap(day_start - 600, rp=0, rr="2026-12-15T18:00:00Z", mp=10),
            snap(day_start + 6000, rp=0, rr="2026-12-16T00:00:00Z", mp=13),
        ]
        est = estimate_today_from_snapshots(snaps, day_start)
        self.assertAlmostEqual(est, 3.0, places=9)

    def test_no_baseline_and_window_started_today_counts_full_window(self):
        day_start = 1_000_000.0
        rr = "2026-12-16T01:00:00Z"  # ends 5h after 2026-12-15T20:00Z, which is after day_start
        # choose day_start safely before window start: use rr timestamp directly
        from datetime import datetime, timezone
        end_ts = datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc).timestamp()
        day_start = end_ts - 6 * 3600
        snaps = [snap(day_start + 3600, rp=20, rr="2026-12-15T20:00:00Z", mp=5)]
        self.assertAlmostEqual(estimate_today_from_snapshots(snaps, day_start), 4.0, places=9)

    def test_monthly_reset_delta_ignored(self):
        day_start = 1_000_000.0
        snaps = [
            snap(day_start - 600, rp=0, rr="x", mp=98, mr="2026-12-01T00:00:00Z"),
            snap(day_start + 600, rp=0, rr="x", mp=1, mr="2027-01-01T00:00:00Z"),
        ]
        est = estimate_today_from_snapshots(snaps, day_start)
        self.assertEqual(est, 0.0)


class ConfigTests(unittest.TestCase):
    def test_roundtrip_and_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            cfg = Config(api_key="oc_sk_test", plan="go-plus", daily_budget_percent=3.5)
            cfg.save(path)
            loaded = Config.load(path)
            self.assertEqual(loaded.api_key, "oc_sk_test")
            self.assertEqual(loaded.plan, "go-plus")
            self.assertAlmostEqual(loaded.daily_budget_percent, 3.5)
            if sys.platform != "win32":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_sync_interval_is_floored_at_ten_minutes(self):
        cfg = Config(sync_interval_sec=5)
        cfg.normalize()
        self.assertEqual(cfg.sync_interval_sec, 600)
        cfg2 = Config(sync_interval_sec=1800)
        cfg2.normalize()
        self.assertEqual(cfg2.sync_interval_sec, 1800)


class DayBoundaryTests(unittest.TestCase):
    def test_before_five_belongs_to_previous_day(self):
        self.assertEqual(shifted_date(datetime(2026, 12, 16, 0, 0), 5), date(2026, 12, 15))
        self.assertEqual(shifted_date(datetime(2026, 12, 16, 4, 59), 5), date(2026, 12, 15))
        self.assertEqual(shifted_date(datetime(2026, 12, 16, 5, 0), 5), date(2026, 12, 16))
        self.assertEqual(shifted_date(datetime(2026, 12, 16, 12, 0), 0), date(2026, 12, 16))

    def test_day_start_timestamp_matches_local_boundary(self):
        ts = day_start_timestamp(date(2026, 12, 15), 5)
        self.assertEqual(datetime.fromtimestamp(ts), datetime(2026, 12, 15, 5, 0))


class SyncMergeTests(unittest.TestCase):
    def test_combines_other_device_days_with_own_local_values(self):
        own_map = {"2026-12-14": 2.0, "2026-12-15": 1.0}
        full_history = [DayUsage(date(2026, 12, 14), 2.0, 5), DayUsage(date(2026, 12, 15), 1.0, 3)]
        payloads = {
            "me": {"device": "me", "name": "Fedora", "updated": 1, "days": {"2026-12-15": 9.0}},
            "other": {
                "device": "other",
                "name": "Windows-PC",
                "updated": 1700000000000,
                "days": {"2026-12-14": 3.0, "2026-12-15": 0.5, "2026-12-10": 7.0},
            },
        }
        history, total, devices = _build_sync_view(
            payloads, "me", "2026-12-15", own_map, "Fedora", full_history, None
        )
        self.assertAlmostEqual(total, 1.5)
        self.assertEqual([d.percent for d in history], [5.0, 1.5])
        self.assertEqual(len(devices), 2)
        self.assertTrue(devices[0].is_self)
        self.assertAlmostEqual(devices[0].today_percent, 1.0)  # own local value wins over server echo
        self.assertEqual(devices[1].name, "Windows-PC")
        self.assertAlmostEqual(devices[1].today_percent, 0.5)
        payloads.pop("me")
        payloads["other"]["updated"] = 0
        payloads["other"]["name"] = "Windows-PC"


if __name__ == "__main__":
    unittest.main()
