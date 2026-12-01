"""Regression coverage for the asymmetric BRTI volatility envelope."""
import math
import unittest

from app.settlement_probability import forecast


class TestVolatilityEnvelope(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000
        self.market = {"target": 60000, "close_ts": self.now + 300}
        self.brti = {
            "status": "STREAMING",
            "authenticated_stream_verified": True,
            "latest_value_usd": 60050,
            "source_ts_ms": self.now * 1000,
            "axiom_received_at_ms": self.now * 1000,
            "completed_minute_sigma_45": 0.001,
        }

    def result(self, fast=None):
        data = dict(self.brti, brti_sigma_5s_3m=fast)
        return forecast(self.market, data, [], self.now)

    def test_quiet_missing_and_invalid_fast_inputs_preserve_baseline(self):
        baseline = self.result()
        self.assertTrue(baseline["available"])
        for fast in (None, 0, -1, True, float("nan"), float("inf"), 0.0001):
            with self.subTest(fast=fast):
                self.assertEqual(self.result(fast), baseline)

    def test_spike_widens_with_correct_units(self):
        baseline = self.result()
        result = self.result(0.001)
        self.assertAlmostEqual(result["volatility_1m"], 0.001 + 0.9 * (math.sqrt(12) * 0.001 - 0.001))
        self.assertEqual(result["volatility_baseline_1m"], 0.001)
        self.assertEqual(result["volatility_source"], "authenticated_BRTI_fast5s_adaptive_blend")
        self.assertGreater(result["prob_above"], 0.5)
        self.assertLess(result["prob_above"], baseline["prob_above"])
        self.assertEqual(result["effective_variance_minutes"], baseline["effective_variance_minutes"])

    def test_missing_minute_baseline_cannot_be_replaced_by_fast_sigma(self):
        self.brti.pop("completed_minute_sigma_45")
        self.assertFalse(self.result(0.001)["available"])

    def test_final_minute_uses_same_envelope_without_changing_average(self):
        self.market["close_ts"] = self.now + 30
        self.brti["settlement_window_stats"] = {
            "window_end_ts": self.market["close_ts"], "complete_prefix": True,
            "observed_seconds": 30, "expected_seconds": 30, "observed_mean_usd": 60020,
        }
        baseline, spike = self.result(), self.result(0.001)
        self.assertTrue(spike["available"])
        self.assertEqual(spike["estimated_final_mean_usd"], baseline["estimated_final_mean_usd"])
        self.assertEqual(spike["effective_variance_minutes"], baseline["effective_variance_minutes"])
        self.assertGreater(spike["volatility_1m"], baseline["volatility_1m"])

    def test_ratio_threshold_and_continuous_weight(self):
        def at_ratio(ratio):
            return self.result(0.001 * ratio / math.sqrt(12))
        below, threshold, middle, cap, above = [
            at_ratio(r) for r in (1.4, 1.5, 2.25, 3.0, 4.0)
        ]
        self.assertEqual(below["volatility_fast_weight"], 0.0)
        self.assertAlmostEqual(threshold["volatility_fast_weight"], 0.0)
        self.assertAlmostEqual(middle["volatility_fast_weight"], 0.45)
        self.assertAlmostEqual(cap["volatility_fast_weight"], 0.9)
        self.assertAlmostEqual(above["volatility_fast_weight"], 0.9)
        self.assertAlmostEqual(middle["volatility_1m"], 0.9 * 0.00225)
        self.assertEqual(middle["volatility_source"], "authenticated_BRTI_fast5s_max_envelope")
        self.assertAlmostEqual(cap["volatility_1m"], 0.0028)
        self.assertAlmostEqual(above["volatility_1m"], 0.0037)
        results = [at_ratio(1.0 + i / 100) for i in range(401)]
        for before, after in zip(results, results[1:]):
            self.assertLessEqual(before["volatility_fast_weight"], after["volatility_fast_weight"])
            self.assertLessEqual(before["volatility_1m"], after["volatility_1m"])
            self.assertGreaterEqual(after["volatility_1m"], 0.001)
