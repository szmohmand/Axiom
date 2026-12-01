"""A BRTI-settlement-aligned BTC15M probability, independent of Kalshi prices.

The official outcome uses a *60-second average* of the CF Bitcoin Real-Time
Index, not an end-point spot tick. In the Brownian log-price approximation,
before the last minute, the future average has variance
    sigma_1m**2 * (seconds_to_close - 40) / 60
rather than sigma_1m**2 * seconds_to_close / 60.
Within the last minute, only authenticated, received, contiguous first
observations per second can contribute to the already-known portion of the
average; the conditional future-average variance shrinks with sum(k**2).
Neither historical index revisions nor unobserved seconds are invented.

Source conventions: Kalshi crypto market rules and CF Benchmarks BRTI.
This model does not ingest Kalshi YES/NO quotes, and creates no orders.
"""
from __future__ import annotations

import logging
import math
import statistics

from .engine import numeric

NU = 4.5


def unavailable(reason):
    return {"available": False, "prob_above": None, "reason": reason,
            "method": "brti-60s-average-student-t-4.5",
            "forecast_type": "official_benchmark_settlement_average",
            "calibrated": False, "trading_actions_enabled": False}


def _sigma_benchmark_only(candles):
    """Fallback derived from *actual BRTI* closes, never exchange spot."""
    if not isinstance(candles, list):
        return None
    if any(not isinstance(c, dict) or
           c.get("source") != "cfbenchmarks_brti_authenticated_live"
           for c in candles[-46:]):
        return None
    closes = [numeric(c.get("close")) for c in candles[-46:]]
    if len(closes) < 31 or any(p is None or p <= 0 for p in closes):
        return None
    returns = [math.log(b / a) for a, b in zip(closes, closes[1:])]
    result = statistics.stdev(returns[-45:])
    return result if math.isfinite(result) and result > 0 else None



def _beta_cf(a, b, x):
    """Bounded continued fraction for the regularized incomplete beta."""
    tiny = 1e-300
    qab, qap, qam = a+b, a+1, a-1
    c, d = 1., 1. - qab*x/qap
    if abs(d) < tiny:
        d = tiny
    d = 1./d
    h = d
    for m in range(1, 201):
        m2 = 2*m
        aa = m*(b-m)*x/((qam+m2)*(a+m2))
        d = 1.+aa*d
        if abs(d) < tiny:
            d = tiny
        c = 1.+aa/c
        if abs(c) < tiny:
            c = tiny
        d = 1./d
        h *= d*c
        aa = -(a+m)*(qab+m)*x/((a+m2)*(qap+m2))
        d = 1.+aa*d
        if abs(d) < tiny:
            d = tiny
        c = 1.+aa/c
        if abs(c) < tiny:
            c = tiny
        d = 1./d
        delta = d*c
        h *= delta
        if abs(delta-1.) < 3e-13:
            break
    return h


def _regularized_beta(x, a, b):
    if x <= 0:
        return 0.
    if x >= 1:
        return 1.
    factor = math.exp(math.lgamma(a+b)-math.lgamma(a)-math.lgamma(b)
                      + a*math.log(x)+b*math.log1p(-x))
    if x < (a+1)/(a+b+2):
        return factor*_beta_cf(a,b,x)/a
    return 1.-factor*_beta_cf(b,a,1-x)/b


def _student_t_cdf(z, nu=NU):
    if z == 0:
        return .5
    x = nu/(nu+z*z)
    tail = .5*_regularized_beta(x,nu/2,.5)
    return 1-tail if z > 0 else tail


def _brti_sigmas(candles, measured_long):
    """Only source-tagged, contiguous BRTI minute closes enter volatility."""
    if not isinstance(candles, list) or len(candles) < 31:
        return None, measured_long
    tail = candles[-46:]
    if any(not isinstance(c, dict) or c.get("source") !=
           "cfbenchmarks_brti_authenticated_live" for c in tail):
        return None, measured_long
    if any("t" not in c for c in tail):
        # Older source-tagged fixtures omit timestamps; preserve their
        # validated long-sigma fallback without fabricating candle times.
        return None, (measured_long if measured_long is not None else
                      _sigma_benchmark_only(candles))
    if any(b["t"]-a["t"] != 60 for a,b in zip(tail,tail[1:])):
        return None, measured_long
    closes = [numeric(c.get("close")) for c in tail]
    if any(p is None or p <= 0 for p in closes):
        return None, measured_long
    returns = [math.log(b/a) for a,b in zip(closes,closes[1:])]
    short = statistics.stdev(returns[-8:])
    long = statistics.stdev(returns[-45:])
    return ((short if math.isfinite(short) and short > 0 else None),
            (measured_long if measured_long is not None else
             long if math.isfinite(long) and long > 0 else None))

def forecast(market, brti, candles, now, *, drift_score=0.0, vol_multiplier=1.0):
    if not isinstance(market, dict) or not isinstance(brti, dict):
        return unavailable("Missing official contract or authenticated BRTI")
    target = numeric(market.get("target"))
    close = numeric(market.get("close_ts"))
    when = numeric(now)
    if target is None or target <= 0 or close is None or when is None:
        return unavailable("Missing official strike or close time")
    remaining = close - when
    if not 0 < remaining <= 900:
        return unavailable("Not a currently open 15-minute contract")
    if (brti.get("status") != "STREAMING" or
            brti.get("authenticated_stream_verified") is not True):
        return unavailable("Authenticated live BRTI stream not available")
    reference = numeric(brti.get("latest_value_usd"))
    event_ms = numeric(brti.get("source_ts_ms"))
    receipt_ms = numeric(brti.get("axiom_received_at_ms"))
    if (reference is None or reference <= 0 or event_ms is None or
            receipt_ms is None or not
            (-2 <= when - event_ms / 1000 <= 5 and
             -2 <= when - receipt_ms / 1000 <= 5)):
        return unavailable("BRTI benchmark stale, invalid or future-dated")

    measured_sigma = numeric(brti.get("completed_minute_sigma_45"))
    if measured_sigma is None or measured_sigma <= 0:
        measured_sigma = None
    short, long = _brti_sigmas(candles, measured_sigma)
    sigma = (.6*short+.4*long if short is not None and long is not None
             else long)
    sigma_source = ("authenticated_BRTI_short8_long45" if short is not None
                    else "authenticated_BRTI_completed_minutes")
    if sigma is None or not math.isfinite(sigma) or sigma <= 0:
        return unavailable("No valid recent BRTI volatility; cannot price settlement uncertainty")

    # Keep the completed-minute baseline; fast observations may widen it
    # but never reduce it. Convert five-second return sigma to one-minute
    # units before applying a conservative microstructure-noise haircut.
    baseline_sigma = sigma
    fast_sigma = numeric(brti.get("brti_sigma_5s_3m"))
    fast_floor = None
    fast_1m = (math.sqrt(12.0) * fast_sigma
               if fast_sigma is not None and fast_sigma > 0 else None)
    if fast_1m is not None and math.isfinite(fast_1m):
        fast_floor = 0.9 * fast_1m
        if fast_floor > sigma:
            sigma = fast_floor
            sigma_source = "authenticated_BRTI_fast5s_max_envelope"

    sigma_eff = sigma
    sigma = sigma_eff * vol_multiplier
    mu = 0.10 * sigma_eff * drift_score
    drift_horizon = min(remaining / 60, 2.0)
    partial_count = 0
    estimated_average = reference
    if remaining >= 60:
        # E[future 60s mean] equals today's benchmark under zero drift.
        # Integrated Brownian variance of the final-minute average adds
        # 1/3 minute, rather than an instantaneous endpoint's full minute.
        # Integrate capped linear log-return drift over the final average,
        # rather than applying terminal drift to the entire settlement window.
        start = (remaining - 60) / 60
        end = remaining / 60
        def integrated_time(t):
            h = min(t, drift_horizon)
            return h*h/2 + drift_horizon*(t-h)
        mean_drift_time = integrated_time(end) - integrated_time(start)
        estimated_average = reference * (1 + mu * mean_drift_time)
        effective_variance_minutes = (remaining - 40) / 60
        method = "unrealized_final_minute_integrated_brownian_variance"
    else:
        # The final interval has already begun. Past observed seconds are
        # locked into the average, so today's spot alone is insufficient.
        window = brti.get("settlement_window_stats")
        if (not isinstance(window, dict) or
                numeric(window.get("window_end_ts")) != close or
                window.get("complete_prefix") is not True):
            return unavailable("Incomplete authenticated BRTI seconds in current closing minute")
        partial_count = window.get("observed_seconds")
        prefix_mean = numeric(window.get("observed_mean_usd"))
        expected_count = window.get("expected_seconds")
        if (isinstance(partial_count, bool) or not isinstance(partial_count, int) or
                partial_count < 0 or partial_count >= 60 or
                expected_count != partial_count or
                (partial_count > 0 and (prefix_mean is None or prefix_mean <= 0))):
            return unavailable("Final-minute BRTI sample coverage invalid")
        unknown = 60 - partial_count
        estimated_average = (
            (partial_count * (prefix_mean if partial_count else 0) +
             reference * (unknown + mu * sum(min(j/60, drift_horizon)
                                               for j in range(1, unknown+1)))) / 60
        )
        # Discrete first-tick-per-second approximation; each future second's
        # Brownian shock influences a decreasing number of remaining readings.
        sum_squares = unknown * (unknown + 1) * (2 * unknown + 1) / 6
        effective_variance_minutes = sum_squares / (60 ** 3)
        method = "observed_final_minute_prefix_conditional_brownian_variance"

    if not (effective_variance_minutes > 0 and math.isfinite(estimated_average)
            and estimated_average > 0):
        return unavailable("Invalid conditional variance or benchmark average")
    z = (estimated_average - target) / (
        reference * sigma * math.sqrt(effective_variance_minutes))
    # Student-t scale is variance-matched to realized BRTI sigma.
    z *= math.sqrt(NU/(NU-2))
    p = max(0.0, min(1.0, _student_t_cdf(z)))
    # Derived diagnostics only, captured by the live service journal. No
    # quote inputs, order decisions, price ticks or automatic parameter tuning.
    logging.getLogger("uvicorn.error").info(
        "BRTI_VOL source_ms=%d eligible=%d floor_active=%d winner=%s "
        "baseline_1m=%.12g fast_raw_5s=%s fast_1m=%s "
        "effective_1m=%.12g remaining_s=%.3f prob_above=%.5f",
        int(event_ms), int(fast_floor is not None),
        int(fast_floor is not None and fast_floor > baseline_sigma),
        sigma_source, baseline_sigma, fast_sigma, fast_1m,
        sigma_eff, remaining, p,
    )
    return {
        "available": True, "prob_above": round(p, 5),
        "prob_below": 1 - round(p, 5),
        "method": "brti-60s-average-student-t-4.5",
        "conditional_method": method, "calibrated": False,
        "forecast_type": "official_benchmark_settlement_average",
        "source": "authenticated_live_CF_BRTI_only",
        "volatility_source": sigma_source,
        "volatility_1m": sigma,
        "sigma_eff": sigma_eff,
        "drift_score": drift_score,
        "drift_per_min": mu,
        "drift_horizon_min": drift_horizon,
        "vol_multiplier": vol_multiplier,
        "volatility_baseline_1m": baseline_sigma,
        "volatility_short_1m": round(short, 9) if short is not None else None,
        "volatility_long_1m": round(long, 9) if long is not None else None,
        "student_t_nu": NU,
        "effective_variance_minutes": effective_variance_minutes,
        "estimated_final_mean_usd": round(estimated_average, 3),
        "observed_final_minute_seconds": partial_count,
        "benchmark_asof_timestamp_ms": int(event_ms),
        "trading_actions_enabled": False,
        "reason": "Actual BRTI benchmark with modeled final 60-second averaging uncertainty",
    }
