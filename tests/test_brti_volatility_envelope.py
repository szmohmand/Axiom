"""Regression coverage for the asymmetric BRTI volatility envelope."""
import math
import unittest
import statistics

from app.brti_live import _three_minute_five_second_sigma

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
        self.assertAlmostEqual(result["volatility_1m"], 0.9 * math.sqrt(12) * 0.001)
        self.assertEqual(result["volatility_baseline_1m"], 0.001)
        self.assertEqual(result["volatility_source"], "authenticated_BRTI_fast5s_max_envelope")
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

    def test_envelope_is_exact_for_all_ratios(self):
        for ratio in (0.5, 1.0, 1.1, 1.5, 2.0, 2.25, 3.0, 4.0, 10.0):
            with self.subTest(ratio=ratio):
                result = self.result(0.001 * ratio / math.sqrt(12))
                self.assertAlmostEqual(result["volatility_1m"],
                                       max(0.001, 0.9 * 0.001 * ratio))

    def test_original_60_40_baseline_is_preserved(self):
        closes = [60000.0]
        for i in range(45):
            amplitude = 0.002 if i >= 37 else 0.0005
            closes.append(closes[-1] * math.exp(amplitude * (-1 if i % 2 else 1)))
        candles = [{"t": self.now - (46-i)*60, "close": close,
                    "source": "cfbenchmarks_brti_authenticated_live"}
                   for i, close in enumerate(closes)]
        data = dict(self.brti, brti_sigma_5s_3m=0.00001)
        result = forecast(self.market, data, candles, self.now)
        returns = [math.log(b/a) for a, b in zip(closes, closes[1:])]
        expected = 0.6 * statistics.stdev(returns[-8:]) + 0.4 * 0.001
        self.assertAlmostEqual(result["volatility_1m"], expected)
        self.assertEqual(result["volatility_source"], "authenticated_BRTI_short8_long45")

    def test_raw_five_second_sigma_is_not_normalized(self):
        start = 1000
        returns = [0.0002 if i % 2 else -0.0002 for i in range(36)]
        price = 60000.0
        seconds = {}
        for i in range(37):
            if i:
                price *= math.exp(returns[i - 1])
            for j in range(5):
                seconds[start + 5 * i + j] = price
        measured = _three_minute_five_second_sigma(seconds, start + 185)
        self.assertAlmostEqual(measured, statistics.stdev(returns), places=12)

    def test_telemetry_reports_floor_trigger_and_winner(self):
        with self.assertLogs("uvicorn.error", level="INFO") as logs:
            self.result()
            self.result(0.0001)
            self.result(0.002 / math.sqrt(12))
            self.result(0.004 / math.sqrt(12))
        self.assertIn("eligible=0 floor_active=0", logs.output[0])
        self.assertIn("eligible=1 floor_active=0", logs.output[1])
        self.assertIn("eligible=1 floor_active=1 winner=authenticated_BRTI_fast5s_max_envelope", logs.output[2])
        self.assertIn("eligible=1 floor_active=1 winner=authenticated_BRTI_fast5s_max_envelope", logs.output[3])
        self.assertIn("effective_1m=", logs.output[3])

    def test_isolated_spike_ages_out_of_rolling_window(self):
        start = 1000
        seconds = {}
        price = 60000.0
        for i in range(80):
            if i:
                price *= math.exp(0.00001 * (-1 if i % 2 else 1)
                                  + (0.003 if i == 37 else 0.0))
            for j in range(5):
                seconds[start + 5 * i + j] = price
        during = _three_minute_five_second_sigma(seconds, start + 5 * 73)
        after = _three_minute_five_second_sigma(seconds, start + 5 * 74)
        self.assertGreater(during, 0.0004)
        self.assertLess(after, 0.00002)
        self.assertGreater(self.result(during)["volatility_1m"], 0.001)
        self.assertEqual(self.result(after)["volatility_1m"], 0.001)

    def test_final_minute_variance_matches_direct_covariance_for_every_prefix(self):
        # Independent Brownian increments: Cov(W_i,W_j)=min(i,j)/60
        # for minute-normalized shocks. The settlement mean divides by 60.
        for n in range(60):
            with self.subTest(observed=n):
                remaining = 59.5 if n == 0 else 60 - n
                self.market["close_ts"] = self.now + remaining
                self.brti["settlement_window_stats"] = {
                    "window_end_ts": self.market["close_ts"],
                    "complete_prefix": True, "observed_seconds": n,
                    "expected_seconds": n, "observed_mean_usd": 60020 if n else None,
                }
                result = self.result()
                self.assertTrue(result["available"])
                k = 60 - n
                direct = sum(min(i, j) for i in range(1, k+1)
                             for j in range(1, k+1)) / 60**3
                self.assertAlmostEqual(result["effective_variance_minutes"], direct, places=14)
                self.assertAlmostEqual(result["estimated_final_mean_usd"],
                                       (n * 60020 + k * 60050) / 60, places=3)

    def test_before_final_minute_integrated_variance(self):
        for remaining in (60, 120, 300, 900):
            self.market["close_ts"] = self.now + remaining
            result = self.result()
            self.assertTrue(result["available"])
            self.assertAlmostEqual(result["effective_variance_minutes"],
                                   (remaining - 60) / 60 + 1/3)

    def test_student_t_variance_matching_and_two_minute_drift_cap(self):
        from app.settlement_probability import _student_t_cdf
        for remaining in (180,300,900):
            self.market["close_ts"] = self.now + remaining
            result = forecast(self.market,self.brti,[],self.now,drift_score=1.,vol_multiplier=1.25)
            self.assertEqual(result["drift_horizon_min"],2.)
            self.assertAlmostEqual(result["drift_per_min"],.0001)
            self.assertAlmostEqual(result["estimated_final_mean_usd"],60050*(1+.0001*2),places=3)
            self.assertAlmostEqual(result["volatility_1m"],.00125)
            expected = _student_t_cdf((60050*(1+.0001*2)-60000) /
                     (60050*.00125*math.sqrt(result["effective_variance_minutes"])) *
                     math.sqrt(4.5/2.5))
            self.assertAlmostEqual(result["prob_above"],expected,places=5)

    def test_final_minute_drift_never_rewrites_locked_prefix(self):
        self.market["close_ts"] = self.now + 30
        self.brti["settlement_window_stats"] = {
            "window_end_ts": self.market["close_ts"],"complete_prefix":True,
            "observed_seconds":30,"expected_seconds":30,"observed_mean_usd":60020}
        up = forecast(self.market,self.brti,[],self.now,drift_score=1.)
        down = forecast(self.market,self.brti,[],self.now,drift_score=-1.)
        expected = (30*60020+60050*(30+.0001*sum(j/60 for j in range(1,31))))/60
        self.assertAlmostEqual(up["estimated_final_mean_usd"],expected,places=3)
        self.assertGreater(up["prob_above"],down["prob_above"])
        self.assertEqual(up["effective_variance_minutes"],down["effective_variance_minutes"])
