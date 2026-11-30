"""Paper-only stochastic BRTI path analysis; no order or quote inputs.

The Gaussian comparator and simulation are original approximations, not a
reproduction of the Semenas paper. Regime weights and coefficients are
uncalibrated hypotheses. The existing Student-t model remains visible.
"""
from __future__ import annotations

import math
import random
import statistics

from .settlement_probability import _student_t_cdf, NU
from .storage import Ledger


def _paper_mark(spot, target, sigma, remaining_steps, observed_sum):
    """Hypothetical model mark at a simulated stopping time, not a future quote."""
    if remaining_steps >= 60:
        average = spot
        variance = (remaining_steps - 40)/60
    else:
        average = (observed_sum + remaining_steps*spot)/60
        k = remaining_steps
        variance = k*(k+1)*(2*k+1)/(6*60**3)
    z = math.log(average/target)/(sigma*math.sqrt(variance))
    return max(0.0,min(1.0,_student_t_cdf(z*math.sqrt(NU/(NU-2)))))


def analyze(market, brti, candles, flow, now, baseline):
    if not baseline.get("available"):
        return {"available": False, "reason": "BRTI baseline unavailable"}
    spot = float(brti["latest_value_usd"])
    target = float(market["target"])
    remaining = float(market["close_ts"]) - now
    sigma = float(baseline["volatility_1m"])
    count = baseline["observed_final_minute_seconds"]
    unknown = 60 - count
    prefix = count * float(brti["settlement_window_stats"]["observed_mean_usd"]) if count else 0.0
    # A log-return normal approximation to the same settlement-average target.
    z = math.log(baseline["estimated_final_mean_usd"] / target) / (
        sigma * math.sqrt(baseline["effective_variance_minutes"]))
    gaussian = 0.5 * math.erfc(-z / math.sqrt(2))
    closes = []
    for c in candles[-9:]:
        if c.get("source") != "cfbenchmarks_brti_authenticated_live":
            closes = []
            break
        p = float(c["close"])
        if not math.isfinite(p) or p <= 0:
            closes = []
            break
        closes.append(p)
    returns = [math.log(b/a) for a,b in zip(closes, closes[1:])]
    observed_drift = statistics.mean(returns) if len(returns) >= 8 else 0.0
    center = math.log(statistics.median(closes)/spot) if closes else 0.0
    f = flow if isinstance(flow, dict) and flow.get("available") else {}
    def bounded(key):
        value = f.get(key)
        return max(-1.0,min(1.0,float(value))) if isinstance(value,(int,float)) and math.isfinite(value) else 0.0
    pressure = (bounded("ofi_30") + bounded("ofi_60") + bounded("cvd_ratio_30")) / 3
    # Flow enters only the hypothetical trend regime, never as a spot price.
    drift = observed_drift + 0.25*sigma*pressure
    pre = max(0, math.ceil(remaining-60))
    steps = pre + unknown
    dt = 1/60
    root_dt = math.sqrt(dt)
    # Fixed seed for repeatability; paired antithetic Brownian shocks.
    rng = random.Random(281)
    modes = ("driftless", "trend", "mean_reversion", "jump_volatility")
    paths_per_mode = 64
    by_mode = {}
    all_means, all_ends, all_highs, all_lows = [], [], [], []
    upper_times, lower_times = [], []
    paper_yes, paper_no = [], []
    simulated_sale_count = {"YES": 0, "NO": 0}
    # Symmetric one-minute-volatility barriers, not executable quote targets.
    upper = spot * math.exp(sigma)
    lower = spot * math.exp(-sigma)
    for mode in modes:
        mode_means = []
        for _ in range(paths_per_mode//2):
            shocks = [rng.gauss(0,1) for _ in range(steps)]
            jumps = [rng.gauss(0,2*sigma) if rng.random() < 0.08*dt else 0.0 for _ in range(steps)] if mode == "jump_volatility" else [0.0]*steps
            vol = [math.exp(0.25*rng.gauss(0,1)) for _ in range((steps+59)//60)] if mode == "jump_volatility" else [1.0]*((steps+59)//60)
            for sign in (1,-1):
                x=0.0
                total=prefix
                hi=lo=spot
                hit_u=hit_l=None
                sale_yes=sale_no=None
                for j in range(steps):
                    mu = drift if mode == "trend" else (0.35*(center-x) if mode == "mean_reversion" else 0.0)
                    x += mu*dt + sign*(sigma*vol[j//60]*root_dt*shocks[j]+jumps[j])
                    p=spot*math.exp(x)
                    if not math.isfinite(p) or p <= 0:
                        raise ValueError("Nonfinite simulated BRTI")
                    hi=max(hi,p); lo=min(lo,p)
                    if j >= pre: total += p
                    left = steps-j-1
                    if hit_u is None and p >= upper:
                        hit_u=j+1
                        if left > 0:
                            mark = _paper_mark(p,target,sigma,left,total)
                            proceeds = mark-Ledger.paper_fee(mark)
                            if proceeds > 0:
                                sale_yes=proceeds
                                simulated_sale_count["YES"] += 1
                    if hit_l is None and p <= lower:
                        hit_l=j+1
                        if left > 0:
                            mark = 1-_paper_mark(p,target,sigma,left,total)
                            proceeds = mark-Ledger.paper_fee(mark)
                            if proceeds > 0:
                                sale_no=proceeds
                                simulated_sale_count["NO"] += 1
                avg=total/60
                win = float(avg >= target)
                paper_yes.append(win if sale_yes is None else sale_yes)
                paper_no.append(1-win if sale_no is None else sale_no)
                mode_means.append(avg); all_means.append(avg)
                all_ends.append(p); all_highs.append(hi); all_lows.append(lo)
                if hit_u is not None: upper_times.append(hit_u)
                if hit_l is not None: lower_times.append(hit_l)
        by_mode[mode] = round(sum(x >= target for x in mode_means)/len(mode_means),5)
    n=len(all_means)
    def quantiles(values):
        ordered=sorted(values)
        return {f"p{q:02d}":round(ordered[int(q/100*(len(ordered)-1))],2) for q in (5,50,95)}
    path_prob=sum(x >= target for x in all_means)/n
    return {"available":True,"calibrated":False,"paper_only":True,
            "method":"equal_weight_hypothetical_regime_paths",
            "paths":n,"remaining_seconds":remaining,
            "student_t_prob_above":baseline["prob_above"],
            "gaussian_prob_above":round(gaussian,5),
            "path_prob_above":round(path_prob,5),
            "regime_probabilities":by_mode,
            "settlement_average":quantiles(all_means),
            "terminal_price":quantiles(all_ends),
            "maximum_price":quantiles(all_highs),
            "minimum_price":quantiles(all_lows),
            "upper_barrier":round(upper,2),"lower_barrier":round(lower,2),
            "upper_hit_probability":round(len(upper_times)/n,5),
            "lower_hit_probability":round(len(lower_times)/n,5),
            "upper_hit_time_seconds_conditional":statistics.median(upper_times) if upper_times else None,
            "lower_hit_time_seconds_conditional":statistics.median(lower_times) if lower_times else None,
            "flow_pressure":round(pressure,5),
            "hypothetical_policy_proceeds":{"YES":statistics.mean(paper_yes),
                                             "NO":statistics.mean(paper_no)},
            "hypothetical_policy_sale_counts":simulated_sale_count,
            "hypothetical_policy_assumption":"Model-mark liquidation at first favorable barrier, after estimated exit fee; otherwise settlement. Not a future bid or executable return.",
            "observed_log_drift_per_min":observed_drift,
            "scenario_log_drift_per_min":drift,
            "note":"Illustrative uncalibrated regime assumptions; discrete second-grid first passage; no proven edge."}
