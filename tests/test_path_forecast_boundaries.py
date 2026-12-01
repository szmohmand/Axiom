"""Boundary regression for the uncalibrated paper-only path component."""
import math

import pytest

from app.path_forecast import analyze


def test_path_requires_available_authenticated_baseline():
    assert analyze({}, {}, [], {}, 0, {"available": False}) == {
        "available": False, "reason": "BRTI baseline unavailable"
    }


def inputs():
    market = {"target": 60000.0, "close_ts": 1060.0}
    brti = {"latest_value_usd": 60000.0}
    baseline = {"available": True, "volatility_1m": 0.001,
                "observed_final_minute_seconds": 0,
                "estimated_final_mean_usd": 60000.0,
                "effective_variance_minutes": 1/3,
                "prob_above": 0.5}
    return market, brti, baseline


@pytest.mark.parametrize("bad", [
    {"source": "exchange_proxy", "close": 61000.0},
    {"source": "cfbenchmarks_brti_authenticated_live", "close": float("nan")},
    {"source": "cfbenchmarks_brti_authenticated_live", "close": 0.0},
])
def test_invalid_candle_does_not_influence_drift_or_center(bad):
    market, brti, baseline = inputs()
    good = {"source": "cfbenchmarks_brti_authenticated_live", "close": 60500.0}
    result = analyze(market, brti, [good, bad], {}, 1000, baseline)
    empty = analyze(market, brti, [], {}, 1000, baseline)
    assert result == empty
    assert result["available"] and result["paper_only"]
    assert not result["calibrated"]
    assert result["paths"] == 256
    assert math.isclose(result["gaussian_prob_above"], 0.5)


def test_partial_settlement_keeps_observed_prefix_in_all_paths():
    market, brti, baseline = inputs()
    baseline.update(observed_final_minute_seconds=59,
                    estimated_final_mean_usd=(59*60100+60000)/60,
                    effective_variance_minutes=1/60**3)
    brti["settlement_window_stats"] = {"observed_mean_usd": 60100.0}
    result = analyze(market, brti, [], {}, 1059, baseline)
    assert result["settlement_average"]["p05"] > 60090
    assert result["settlement_average"]["p95"] < 60110
    assert result["path_prob_above"] == 1.0
    assert result == analyze(market, brti, [], {}, 1059, baseline)


def test_observed_drift_is_not_clipped_to_half_sigma():
    market, brti, baseline = inputs()
    candles = [{"source": "cfbenchmarks_brti_authenticated_live",
                "close": 60000 * math.exp(i * .002)} for i in range(9)]
    result = analyze(market, brti, candles, {}, 1000, baseline)
    assert result["observed_log_drift_per_min"] == pytest.approx(.002)
    assert result["scenario_log_drift_per_min"] == pytest.approx(.002)
    assert result["scenario_log_drift_per_min"] > baseline["volatility_1m"] * .5


def test_nonfinite_simulated_price_is_rejected():
    import sys
    market,brti,baseline=inputs()
    spot=sys.float_info.max
    market["target"]=spot
    brti["latest_value_usd"]=spot
    baseline["estimated_final_mean_usd"]=spot
    with pytest.raises(ValueError,match="Nonfinite simulated BRTI"):
        analyze(market,brti,[],{},1000,baseline)
