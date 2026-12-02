"""Deterministic 7-step multi-timeframe candle & wick projection engine.

Runs pure Python math on AXIOM's live BRTI candles with zero external
dependencies (no Playwright, no Groq API calls).
"""
from __future__ import annotations

import json
import os
import statistics
import time
import urllib.request
from typing import Any

DEFAULT_STATE_URL = "http://127.0.0.1:8000/api/state"


def _candle_ts(c: dict[str, Any]) -> float:
    for key in ("ts", "timestamp", "time", "open_ts", "t"):
        if c.get(key) is not None:
            val = float(c[key])
            return val / 1000.0 if val > 1e12 else val
    return 0.0


def _normalize_candles(raw: list[dict[str, Any]] | None) -> list[dict[str, float]]:
    out: list[dict[str, float]] = []
    for c in raw or []:
        try:
            o = float(c["open"])
            h = float(c["high"])
            l = float(c["low"])
            cl = float(c["close"])
            ts = _candle_ts(c)
            out.append({"ts": ts, "open": o, "high": h, "low": l, "close": cl})
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda x: x["ts"])
    return out


def _rollup(candles_1m: list[dict[str, float]], period_sec: int) -> list[dict[str, float]]:
    """Aggregate 1m candles into higher-timeframe buckets (3m, 5m, 15m, 30m)."""
    if not candles_1m:
        return []
    buckets: dict[int, dict[str, float]] = {}
    for c in candles_1m:
        bucket_ts = int(c["ts"] // period_sec) * period_sec
        if bucket_ts not in buckets:
            buckets[bucket_ts] = {
                "ts": float(bucket_ts),
                "open": c["open"],
                "high": c["high"],
                "low": c["low"],
                "close": c["close"],
            }
        else:
            b = buckets[bucket_ts]
            b["high"] = max(b["high"], c["high"])
            b["low"] = min(b["low"], c["low"])
            b["close"] = c["close"]
    return [buckets[k] for k in sorted(buckets)]


def _compute_rsi(closes: list[float], period: int = 14) -> float | None:
    if len(closes) < 2:
        return None
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    window = deltas[-period:] if len(deltas) >= period else deltas
    gains = [d for d in window if d > 0]
    losses = [-d for d in window if d < 0]
    avg_gain = sum(gains) / len(window)
    avg_loss = sum(losses) / len(window)
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def _fetch_local_state() -> dict[str, Any]:
    url = os.environ.get("VISION_STATE_URL", DEFAULT_STATE_URL).strip() or DEFAULT_STATE_URL
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _detect_walls(
    candles_30m: list[dict[str, float]],
    price: float,
) -> tuple[float | None, float | None]:
    """Step 3: Find nearest 30m resistance above and support below."""
    window = candles_30m[-30:]
    resistances: list[float] = []
    supports: list[float] = []

    # Swing pivots (higher than 2 bars on either side / lower than 2 bars on either side)
    for i in range(2, len(window) - 2):
        h = window[i]["high"]
        if (
            h > window[i - 1]["high"]
            and h > window[i - 2]["high"]
            and h > window[i + 1]["high"]
            and h > window[i + 2]["high"]
        ):
            resistances.append(h)
        l = window[i]["low"]
        if (
            l < window[i - 1]["low"]
            and l < window[i - 2]["low"]
            and l < window[i + 1]["low"]
            and l < window[i + 2]["low"]
        ):
            supports.append(l)

    # Fallback horizontal body ledges if history is still warming up
    for c in window[:-1]:
        body_top = max(c["open"], c["close"])
        body_bot = min(c["open"], c["close"])
        if body_top > price:
            resistances.append(body_top)
        if body_bot < price:
            supports.append(body_bot)

    above = [r for r in resistances if r > price]
    below = [s for s in supports if s < price]
    nearest_res = min(above) if above else None
    nearest_sup = max(below) if below else None
    return nearest_res, nearest_sup


def _macro_bias(candles_30m: list[dict[str, float]], rsi_30m: float | None) -> str:
    """Step 3: Determine 30m trend bias via RSI(14) + higher highs / higher lows."""
    hh_hl = 0
    if len(candles_30m) >= 3:
        a, b = candles_30m[-3], candles_30m[-2]
        if b["high"] > a["high"] and b["low"] > a["low"]:
            hh_hl = 1
        elif b["high"] < a["high"] and b["low"] < a["low"]:
            hh_hl = -1

    if rsi_30m is not None:
        if rsi_30m > 50 and hh_hl >= 0:
            return "BULLISH"
        if rsi_30m < 50 and hh_hl <= 0:
            return "BEARISH"
    if hh_hl > 0:
        return "BULLISH"
    if hh_hl < 0:
        return "BEARISH"
    return "NEUTRAL"


def _expected_range(closed_15m: list[dict[str, float]]) -> float:
    """Step 4: Average height of last 8 closed 15m candles, dropping >2x median outliers."""
    sample = closed_15m[-8:]
    heights = [max(0.01, c["high"] - c["low"]) for c in sample]
    if not heights:
        return 0.0
    med = statistics.median(heights)
    filtered = [h for h in heights if h <= 2.0 * med] or heights
    return sum(filtered) / len(filtered)


def _handover_wick(
    candles_1m: list[dict[str, float]],
    candles_3m: list[dict[str, float]],
    trend_bias: str,
) -> str:
    """Step 6: Determine first-forming wick from the last 2-3 closed 1m and 3m bars."""
    recent_1m = candles_1m[-3:-1] if len(candles_1m) >= 3 else candles_1m[-2:]
    recent_3m = candles_3m[-3:-1] if len(candles_3m) >= 3 else candles_3m[-2:]

    up_1m = bool(recent_1m) and all(c["close"] >= c["open"] for c in recent_1m)
    dn_1m = bool(recent_1m) and all(c["close"] < c["open"] for c in recent_1m)
    up_3m = bool(recent_3m) and all(c["close"] >= c["open"] for c in recent_3m)
    dn_3m = bool(recent_3m) and all(c["close"] < c["open"] for c in recent_3m)

    if up_1m and up_3m:
        return "LONG_UPPER_WICK" if trend_bias == "BEARISH" else "TINY_LOWER"
    if dn_1m and dn_3m:
        return "LONG_LOWER_WICK" if trend_bias == "BULLISH" else "TINY_UPPER"
    if dn_1m and trend_bias == "BULLISH":
        return "LONG_LOWER_WICK"
    if up_1m and trend_bias == "BEARISH":
        return "LONG_UPPER_WICK"
    return "BALANCED"


def analyze_charts(
    market: dict[str, Any] | None = None,
    spot: float | None = None,
    model: dict[str, Any] | None = None,
    candles: list[dict[str, Any]] | None = None,
    candles_5m: list[dict[str, Any]] | None = None,
    candles_15m: list[dict[str, Any]] | None = None,
    now_ts: float | None = None,
    **_: Any,
) -> dict[str, Any]:
    """Run the 7-step deterministic candle & wick projection on live BRTI candles."""
    ts = float(now_ts if now_ts is not None else time.time())

    # Step 1: Data ingestion (auto-fetch local /api/state if candles were not passed in)
    if not candles:
        state = _fetch_local_state()
        candles = state.get("candles") or []
        candles_5m = candles_5m or state.get("candles_5m") or []
        candles_15m = candles_15m or state.get("candles_15m") or []
        if spot is None:
            spot = state.get("spot")
        if market is None:
            market = state.get("market")

    c1m = _normalize_candles(candles)
    if len(c1m) < 5:
        return {
            "available": False,
            "bias": "NEUTRAL",
            "summary": f"Waiting for enough 1m BRTI candles ({len(c1m)}/5 captured).",
            "updated_at": ts,
        }

    c3m = _rollup(c1m, 180)
    c5m = _normalize_candles(candles_5m) or _rollup(c1m, 300)
    c15m = _normalize_candles(candles_15m) or _rollup(c1m, 900)
    c30m = _rollup(c1m, 1800)

    current_price = float(spot) if spot is not None else c1m[-1]["close"]

    # Step 2: Clock-Sync & Noise Filter
    sec_left_15m = int(900 - (ts % 900))
    sec_left_30m = int(1800 - (ts % 1800))
    unformed = sec_left_15m > 600
    phase_30m = "FIRST_HALF" if sec_left_30m > 900 else "SECOND_HALF"

    # Step 3: Macro Map & Wall Detection (30m)
    rsi_30m = _compute_rsi([c["close"] for c in c30m], 14)
    rsi_15m = _compute_rsi([c["close"] for c in c15m], 14)
    trend_bias = _macro_bias(c30m, rsi_30m)
    nearest_res, nearest_sup = _detect_walls(c30m, current_price)

    # Step 4: The Ruler (15m Expected Range)
    closed_15m = c15m[:-1] if len(c15m) >= 2 else c15m
    projected_open = c15m[-1]["close"] if c15m else current_price
    exp_range = _expected_range(closed_15m) or max(1.0, current_price * 0.0015)

    # Step 5: Candle Anatomy & Trap Detection (15m)
    last_closed = closed_15m[-1]
    prev_closed = closed_15m[-2] if len(closed_15m) >= 2 else None

    body = abs(last_closed["close"] - last_closed["open"])
    total_range = max(0.01, last_closed["high"] - last_closed["low"])
    upper_wick = last_closed["high"] - max(last_closed["open"], last_closed["close"])
    lower_wick = min(last_closed["open"], last_closed["close"]) - last_closed["low"]

    doji = body < 0.15 * total_range
    box_high = last_closed["high"] if doji else None
    box_low = last_closed["low"] if doji else None

    near_res = nearest_res is not None and abs(nearest_res - current_price) <= 0.25 * exp_range
    near_sup = nearest_sup is not None and abs(current_price - nearest_sup) <= 0.25 * exp_range

    exhaustion = False
    if prev_closed is not None:
        same_color = (last_closed["close"] >= last_closed["open"]) == (
            prev_closed["close"] >= prev_closed["open"]
        )
        prev_body = max(0.01, abs(prev_closed["close"] - prev_closed["open"]))
        if same_color and body < 0.40 * prev_body and (near_res or near_sup):
            exhaustion = True

    squeeze = len(closed_15m) >= 4 and all(
        (c["high"] - c["low"]) < 0.70 * exp_range for c in closed_15m[-4:]
    )
    range_multiplier = 1.35 if squeeze else 1.0

    # Step 6: Handover & First-Wick Logic (5m, 3m, 1m)
    first_wick = _handover_wick(c1m, c3m, trend_bias)
    short_term_break_bear = (
        len(c5m) >= 2
        and len(c3m) >= 2
        and c5m[-1]["close"] < c5m[-2]["low"]
        and c3m[-1]["close"] < c3m[-2]["low"]
    )
    short_term_break_bull = (
        len(c5m) >= 2
        and len(c3m) >= 2
        and c5m[-1]["close"] > c5m[-2]["high"]
        and c3m[-1]["close"] > c3m[-2]["high"]
    )

    # Step 7: Projection Decision Tree
    target_range = exp_range * range_multiplier
    invalidation_price: float | None = None
    trigger_rule = "OPEN_SPACE"

    if exhaustion:
        trigger_rule = "EXHAUSTION_AT_WALL"
        sprint_up = last_closed["close"] >= last_closed["open"]
        projected_color = "RED" if sprint_up else "GREEN"
        if sprint_up:
            proj_high = max(projected_open + target_range * 0.45, nearest_res or projected_open)
            proj_low = projected_open - target_range * 0.55
            proj_close = projected_open - target_range * 0.35
            invalidation_price = proj_high
        else:
            proj_low = min(projected_open - target_range * 0.45, nearest_sup or projected_open)
            proj_high = projected_open + target_range * 0.55
            proj_close = projected_open + target_range * 0.35
            invalidation_price = proj_low
    elif doji:
        trigger_rule = "DOJI_TRAP_BOX"
        if upper_wick > 2.0 * lower_wick and near_res:
            projected_color = "RED"
        elif lower_wick > 2.0 * upper_wick and near_sup:
            projected_color = "GREEN"
        else:
            projected_color = "GREEN" if trend_bias != "BEARISH" else "RED"

        if projected_color == "GREEN":
            proj_low = projected_open - target_range * 0.25
            proj_high = proj_low + target_range
            proj_close = projected_open + target_range * 0.55
            invalidation_price = box_low
        else:
            proj_high = projected_open + target_range * 0.25
            proj_low = proj_high - target_range
            proj_close = projected_open - target_range * 0.55
            invalidation_price = box_high
    else:
        if trend_bias == "BULLISH" and short_term_break_bear:
            trigger_rule = "TIMEFRAME_FIGHT_PULLBACK"
            projected_color = "RED"
        elif trend_bias == "BEARISH" and short_term_break_bull:
            trigger_rule = "TIMEFRAME_FIGHT_PULLBACK"
            projected_color = "GREEN"
        else:
            projected_color = "GREEN" if trend_bias != "BEARISH" else "RED"

        if projected_color == "GREEN":
            lower_ratio = 0.12 if first_wick == "TINY_LOWER" else 0.32
            proj_low = projected_open - target_range * lower_ratio
            proj_high = proj_low + target_range
            proj_close = projected_open + target_range * 0.55
            invalidation_price = nearest_sup if nearest_sup is not None else proj_low
        else:
            upper_ratio = 0.12 if first_wick == "TINY_UPPER" else 0.32
            proj_high = projected_open + target_range * upper_ratio
            proj_low = proj_high - target_range
            proj_close = projected_open - target_range * 0.55
            invalidation_price = nearest_res if nearest_res is not None else proj_high

    bias = "ABOVE" if projected_color == "GREEN" else "BELOW"
    flags = [
        name
        for name, active in (
            ("UNFORMED_15M", unformed),
            ("DOJI", doji),
            ("EXHAUSTION", exhaustion),
            ("SQUEEZE_1.35x", squeeze),
        )
        if active
    ]

    summary = (
        f"Next 15m: {projected_color} ({trigger_rule}) | "
        f"O {projected_open:,.2f} / H {proj_high:,.2f} / L {proj_low:,.2f} / C {proj_close:,.2f} | "
        f"30m {trend_bias} ({phase_30m}, {sec_left_15m}s left on 15m) | "
        f"First wick: {first_wick} | "
        f"Invalidation: {invalidation_price:,.2f}"
        + (f" | Flags: {', '.join(flags)}" if flags else "")
    )

    return {
        "available": True,
        "bias": bias,
        "summary": summary,
        "updated_at": ts,
        "clock": {
            "sec_left_15m": sec_left_15m,
            "sec_left_30m": sec_left_30m,
            "unformed_15m": unformed,
            "phase_30m": phase_30m,
        },
        "macro": {
            "trend_bias": trend_bias,
            "rsi_30m": round(rsi_30m, 2) if rsi_30m is not None else None,
            "rsi_15m": round(rsi_15m, 2) if rsi_15m is not None else None,
            "nearest_resistance": nearest_res,
            "nearest_support": nearest_sup,
        },
        "traps": {
            "doji": doji,
            "exhaustion": exhaustion,
            "squeeze": squeeze,
            "range_multiplier": range_multiplier,
            "box_high": box_high,
            "box_low": box_low,
        },
        "handover": {
            "first_wick": first_wick,
            "expected_range": round(exp_range, 2),
        },
        "projection": {
            "color": projected_color,
            "rule": trigger_rule,
            "open": round(projected_open, 2),
            "high": round(proj_high, 2),
            "low": round(proj_low, 2),
            "close": round(proj_close, 2),
            "invalidation_price": round(invalidation_price, 2) if invalidation_price is not None else None,
        },
    }
