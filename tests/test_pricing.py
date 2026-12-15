"""Unit tests for pricing / allowance calculations (no network required)."""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from opencode_limits_meter.pricing import compute_usage, multiplier_factor  # noqa: E402

DEEPSEEK = {
    "id": "deepseek-v4.1-flash",
    "cost": {
        "text": {
            "input": {"price": 0.15, "cache": {"read": 0.003}},
            "output": {"price": 0.6},
        },
        "multipliers": [
            {
                "when": {
                    "utc_days": {"in": ["mon", "tue", "wed", "thu", "fri"]},
                    "any": [
                        {"all": [{"utc_hours": {"gte": "01:00"}}, {"utc_hours": {"lt": "04:00"}}]},
                        {"all": [{"utc_hours": {"gte": "06:00"}}, {"utc_hours": {"lt": "10:00"}}]},
                    ],
                },
                "factor": 2,
            }
        ],
    },
    "go": {"monthly_usage": {"go": 100, "go-plus": 200, "go-teams": 105}},
}

KIMI = {
    "id": "kimi-k3",
    "cost": {
        "text": {
            "input": {"price": 3, "cache": {"read": 0.3, "write": 3}},
            "output": {"price": 15},
        }
    },
    "go": {"monthly_usage": {"go": 15, "go-plus": 60, "go-teams": 20}},
}

FREE = {
    "id": "free-model",
    "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
    "go": {"monthly_usage": None},
}

TTL_WRITE = {
    "id": "qwen4-max",
    "cost": {
        "text": {
            "input": {"price": 1.5, "cache": {"read": 0.075, "write": {"5m": 1.875, "1h": 3}}},
            "output": {"price": 4.5},
        }
    },
    "go": {"monthly_usage": {"go": 15}},
}


class PricingTests(unittest.TestCase):
    def test_tokens_to_usd_and_percent(self):
        tokens = {"input": 1_000_000, "output": 1_000_000, "cache": {"read": 1_000_000, "write": 0}}
        usd, pct = compute_usage(DEEPSEEK, tokens, ts=0)  # 1970-01-01 is Thursday, 00:00 UTC
        self.assertAlmostEqual(usd, 0.15 + 0.6 + 0.003, places=9)
        self.assertAlmostEqual(pct, usd / 100 * 100, places=9)

    def test_reasoning_is_billed_at_output_price(self):
        # OpenCode's DB keeps visible output and reasoning in separate fields and
        # its own cost estimator charges (output + reasoning) * output price.
        tokens = {"input": 0, "output": 1_000_000, "reasoning": 5_000_000}
        usd, _ = compute_usage(DEEPSEEK, tokens, ts=0)
        self.assertAlmostEqual(usd, (1 + 5) * 0.6, places=9)

    def test_long_context_overrides(self):
        luna = {
            "id": "gpt-6-luna",
            "cost": {
                "text": {
                    "input": {
                        "price": 0.1,
                        "cache": {"read": 0.01, "write": {"30m": 0.125, "12h": 0.25}},
                        "overrides": [
                            {
                                "when": {"context": {"gt": 272000}},
                                "price": 0.2,
                                "cache": {"read": 0.02, "write": {"30m": 0.25, "12h": 0.5}},
                            }
                        ],
                    },
                    "output": {
                        "price": 0.5,
                        "overrides": [{"when": {"context": {"gt": 272000}}, "price": 0.75}],
                    },
                }
            },
            "go": {"monthly_usage": {"go": 15}},
        }
        # Context = input + cache.read + cache.write = 300k > 272k -> override prices apply.
        tokens = {"input": 300_000, "output": 1_000_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}
        usd, pct = compute_usage(luna, tokens, ts=0)
        expected = (300_000 * 0.2 + 1_000_000 * 0.75) / 1_000_000
        self.assertAlmostEqual(usd, expected, places=9)
        self.assertAlmostEqual(pct, expected / 15 * 100, places=9)
        # Below threshold -> base prices.
        tokens_small = {"input": 200_000, "output": 1_000_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}
        usd_small, _ = compute_usage(luna, tokens_small, ts=0)
        self.assertAlmostEqual(usd_small, (200_000 * 0.1 + 1_000_000 * 0.5) / 1_000_000, places=9)
        # Cache read counts toward the context threshold as well.
        tokens_cache = {"input": 100_000, "output": 1_000_000, "reasoning": 0, "cache": {"read": 200_000, "write": 0}}
        usd_cache, _ = compute_usage(luna, tokens_cache, ts=0)
        expected_cache = (100_000 * 0.2 + 1_000_000 * 0.75 + 200_000 * 0.02) / 1_000_000
        self.assertAlmostEqual(usd_cache, expected_cache, places=9)

    def test_peak_multiplier(self):
        tue_0200 = datetime(2026, 12, 15, 2, 0, tzinfo=timezone.utc).timestamp()
        tue_0500 = datetime(2026, 12, 15, 5, 0, tzinfo=timezone.utc).timestamp()
        sat_0200 = datetime(2026, 12, 19, 2, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(multiplier_factor(DEEPSEEK, tue_0200), 2.0)
        self.assertEqual(multiplier_factor(DEEPSEEK, tue_0500), 1.0)
        self.assertEqual(multiplier_factor(DEEPSEEK, sat_0200), 1.0)
        tokens = {"input": 1_000_000, "output": 0, "cache": {}}
        usd, _ = compute_usage(DEEPSEEK, tokens, tue_0200)
        self.assertAlmostEqual(usd, 0.15 * 2, places=9)

    def test_per_model_limits_share_monthly_allowance(self):
        # $1.50 on a $15-limit model == 10% of the monthly allowance.
        tokens = {"input": 500_000, "output": 0, "cache": {}}  # 0.5M * $3 = $1.50
        usd, pct = compute_usage(KIMI, tokens, ts=0)
        self.assertAlmostEqual(usd, 1.5, places=9)
        self.assertAlmostEqual(pct, 10.0, places=9)
        usd2, pct2 = compute_usage(KIMI, tokens, ts=0, plan="go-plus")
        self.assertAlmostEqual(usd2, 1.5, places=9)
        self.assertAlmostEqual(pct2, 2.5, places=9)

    def test_free_model_contributes_zero(self):
        tokens = {"input": 1_000_000, "output": 1_000_000, "cache": {}}
        self.assertEqual(compute_usage(FREE, tokens, ts=0), (0.0, 0.0))

    def test_cache_write_price_numeric_and_ttl_dict(self):
        tokens = {"input": 0, "output": 0, "cache": {"read": 0, "write": 1_000_000}}
        usd, _ = compute_usage(KIMI, tokens, ts=0)
        self.assertAlmostEqual(usd, 3.0, places=9)
        usd2, _ = compute_usage(TTL_WRITE, tokens, ts=0)
        self.assertAlmostEqual(usd2, 1.875, places=9)  # cheapest TTL tier


if __name__ == "__main__":
    unittest.main()
