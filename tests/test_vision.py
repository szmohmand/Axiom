"""Unit tests for the deterministic 7-step engine in app/vision_analyst.py."""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from app import vision_analyst as va


def _make_1m_series(
    start_ts: int,
    count: int,
    start_price: float = 100.0,
    step: float = 1.0,
) -> list[dict[str, float]]:
    candles: list[dict[str, float]] = []
    price = start_price
    for i in range(count):
        o = price
        c = price + step
        h = max(o, c) + 0.5
        l = min(o, c) - 0.5
        candles.append(
            {"ts": float(start_ts + i * 60), "open": o, "high": h, "low": l, "close": c}
        )
        price = c
    return candles


def test_helpers_ts_normalize_rollup_rsi_and_range() -> None:
    assert va._candle_ts({"ts": 1_700_000_000_000}) == 1_700_000_000.0
    assert va._candle_ts({"timestamp": 1_700_000_000}) == 1_700_000_000.0
    assert va._candle_ts({}) == 0.0

    raw = [
        {"ts": 120, "open": 10, "high": 12, "low": 9, "close": 11},
        {"ts": 60, "open": "bad", "high": 12, "low": 9, "close": 11},
        {"ts": 60, "open": 9, "high": 11, "low": 8, "close": 10},
    ]
    norm = va._normalize_candles(raw)
    assert len(norm) == 2
    assert norm[0]["ts"] == 60.0

    assert va._rollup([], 300) == []
    rolled = va._rollup(norm, 300)
    assert len(rolled) == 1
    assert rolled[0]["high"] == 12.0 and rolled[0]["low"] == 8.0

    assert va._compute_rsi([100.0]) is None
    assert va._compute_rsi([100.0, 100.0, 100.0]) == 50.0
    assert va._compute_rsi([100.0, 101.0, 102.0]) == 100.0
    rsi_mixed = va._compute_rsi([100.0 + (i % 3) for i in range(20)], period=14)
    assert rsi_mixed is not None and 0.0 < rsi_mixed < 100.0

    assert va._expected_range([]) == 0.0
    # Outlier (height=100) should be filtered out against normal height=2
    bars = [{"high": 102.0, "low": 100.0} for _ in range(7)] + [{"high": 200.0, "low": 100.0}]
    assert va._expected_range(bars) == 2.0


def test_detect_walls_and_macro_bias_branches() -> None:
    # 7 bars with a clear swing high at index 2 and swing low at index 4
    c30 = [
        {"open": 100, "high": 101, "low": 99, "close": 100},
        {"open": 100, "high": 102, "low": 98, "close": 101},
        {"open": 101, "high": 110, "low": 100, "close": 105},  # swing high
        {"open": 105, "high": 104, "low": 97, "close": 98},
        {"open": 98, "high": 99, "low": 90, "close": 95},      # swing low
        {"open": 95, "high": 100, "low": 94, "close": 99},
        {"open": 99, "high": 101, "low": 98, "close": 100},
    ]
    res, sup = va._detect_walls(c30, 100.0)
    assert res is not None and res > 100.0
    assert sup is not None and sup < 100.0

    # No walls above/below extreme prices
    res_none, _ = va._detect_walls(c30, 500.0)
    _, sup_none = va._detect_walls(c30, 1.0)
    assert res_none is None and sup_none is None

    # Macro bias branches: RSI + HH/HL, LH/LL, and RSI=None fallbacks
    bull_bars = [
        {"open": 10, "high": 12, "low": 9, "close": 11},
        {"open": 11, "high": 14, "low": 10, "close": 13},
        {"open": 13, "high": 15, "low": 12, "close": 14},
    ]
    bear_bars = [
        {"open": 14, "high": 15, "low": 12, "close": 13},
        {"open": 13, "high": 13, "low": 10, "close": 11},
        {"open": 11, "high": 11, "low": 9, "close": 10},
    ]
    flat_bars = [
        {"open": 10, "high": 11, "low": 9, "close": 10},
        {"open": 10, "high": 11, "low": 9, "close": 10},
        {"open": 10, "high": 11, "low": 9, "close": 10},
    ]
    assert va._macro_bias(bull_bars, 60.0) == "BULLISH"
    assert va._macro_bias(bear_bars, 40.0) == "BEARISH"
    assert va._macro_bias(bull_bars, None) == "BULLISH"
    assert va._macro_bias(bear_bars, None) == "BEARISH"
    assert va._macro_bias(flat_bars, None) == "NEUTRAL"


def test_handover_wick_all_branches() -> None:
    up = [{"open": 10, "close": 11}, {"open": 11, "close": 12}, {"open": 12, "close": 13}]
    dn = [{"open": 13, "close": 12}, {"open": 12, "close": 11}, {"open": 11, "close": 10}]
    mix = [{"open": 10, "close": 11}, {"open": 11, "close": 10}]

    assert va._handover_wick(up, up, "BULLISH") == "TINY_LOWER"
    assert va._handover_wick(up, up, "BEARISH") == "LONG_UPPER_WICK"
    assert va._handover_wick(dn, dn, "BULLISH") == "LONG_LOWER_WICK"
    assert va._handover_wick(dn, dn, "BEARISH") == "TINY_UPPER"
    assert va._handover_wick(dn, mix, "BULLISH") == "LONG_LOWER_WICK"
    assert va._handover_wick(up, mix, "BEARISH") == "LONG_UPPER_WICK"
    assert va._handover_wick(mix, mix, "NEUTRAL") == "BALANCED"


def test_analyze_charts_auto_fetch_and_insufficient_candles() -> None:
    payload = json.dumps({"candles": [{"ts": 60, "open": 1, "high": 2, "low": 1, "close": 2}], "spot": 2.0}).encode()
    mock_resp = MagicMock()
    mock_resp.read.return_value = payload
    mock_resp.__enter__.return_value = mock_resp

    with patch("urllib.request.urlopen", return_value=mock_resp):
        res = va.analyze_charts(now_ts=1_700_000_000.0)

    assert res["available"] is False
    assert res["bias"] == "NEUTRAL"


def test_analyze_charts_open_space_bull_and_bear() -> None:
    # Bullish trend, FIRST_HALF of 30m, unformed 15m (>600s left)
    c1m_bull = _make_1m_series(1_700_000_000, 120, start_price=100.0, step=0.5)
    res_bull = va.analyze_charts(candles=c1m_bull, spot=160.0, now_ts=1_700_000_100.0)
    assert res_bull["available"] is True
    assert res_bull["bias"] == "ABOVE"
    assert res_bull["projection"]["color"] == "GREEN"

    # Bearish trend, SECOND_HALF of 30m
    c1m_bear = _make_1m_series(1_700_000_000, 120, start_price=200.0, step=-0.5)
    res_bear = va.analyze_charts(candles=c1m_bear, spot=140.0, now_ts=1_700_001_200.0)
    assert res_bear["available"] is True
    assert res_bear["bias"] == "BELOW"
    assert res_bear["projection"]["color"] == "RED"


def test_analyze_charts_exhaustion_up_and_down() -> None:
    c1m = _make_1m_series(1_700_000_000, 90, start_price=100.0, step=0.2)
    # Build 15m candles where last closed candle shrinks (<40% of prev body) right near resistance
    c15m_up = [
        {"ts": 1_700_000_000, "open": 100, "high": 106, "low": 99, "close": 105},
        {"ts": 1_700_000_900, "open": 105, "high": 115, "low": 104, "close": 115},  # prev big green (body=10)
        {"ts": 1_700_001_800, "open": 115, "high": 117, "low": 114, "close": 116},  # tiny green (body=1 < 4)
        {"ts": 1_700_002_700, "open": 116, "high": 117, "low": 115, "close": 116},
    ]
    with patch.object(va, "_detect_walls", return_value=(116.5, 90.0)):
        res_up = va.analyze_charts(candles=c1m, candles_15m=c15m_up, spot=116.0, now_ts=1_700_002_800.0)
    assert res_up["traps"]["exhaustion"] is True
    assert res_up["projection"]["rule"] == "EXHAUSTION_AT_WALL"
    assert res_up["projection"]["color"] == "RED"

    # Downward sprint exhaustion near support -> flips GREEN
    c15m_dn = [
        {"ts": 1_700_000_000, "open": 120, "high": 121, "low": 114, "close": 115},
        {"ts": 1_700_000_900, "open": 115, "high": 116, "low": 104, "close": 105},  # prev big red (body=10)
        {"ts": 1_700_001_800, "open": 105, "high": 106, "low": 103, "close": 104},  # tiny red (body=1 < 4)
        {"ts": 1_700_002_700, "open": 104, "high": 105, "low": 103, "close": 104},
    ]
    with patch.object(va, "_detect_walls", return_value=(130.0, 103.5)):
        res_dn = va.analyze_charts(candles=c1m, candles_15m=c15m_dn, spot=104.0, now_ts=1_700_002_800.0)
    assert res_dn["traps"]["exhaustion"] is True
    assert res_dn["projection"]["color"] == "GREEN"


def test_analyze_charts_doji_and_squeeze_and_timeframe_fights() -> None:
    c1m = _make_1m_series(1_700_000_000, 90, start_price=100.0, step=0.2)

    # Doji with long upper wick near resistance -> RED
    c15m_doji_res = [
        {"ts": 1_700_000_000, "open": 100, "high": 110, "low": 90, "close": 105},
        {"ts": 1_700_000_900, "open": 105, "high": 115, "low": 104, "close": 105.2},  # doji, upper_wick=9.8
        {"ts": 1_700_001_800, "open": 105.2, "high": 106, "low": 104, "close": 105.2},
    ]
    with patch.object(va, "_detect_walls", return_value=(106.0, 90.0)):
        r1 = va.analyze_charts(candles=c1m, candles_15m=c15m_doji_res, spot=105.2, now_ts=1_700_002_000.0)
    assert r1["traps"]["doji"] is True and r1["projection"]["color"] == "RED"

    # Doji with long lower wick near support -> GREEN
    c15m_doji_sup = [
        {"ts": 1_700_000_000, "open": 100, "high": 110, "low": 90, "close": 105},
        {"ts": 1_700_000_900, "open": 105, "high": 106, "low": 95, "close": 105.2},  # doji, lower_wick=10
        {"ts": 1_700_001_800, "open": 105.2, "high": 106, "low": 104, "close": 105.2},
    ]
    with patch.object(va, "_detect_walls", return_value=(130.0, 104.5)):
        r2 = va.analyze_charts(candles=c1m, candles_15m=c15m_doji_sup, spot=105.2, now_ts=1_700_002_000.0)
    assert r2["traps"]["doji"] is True and r2["projection"]["color"] == "GREEN"

    # Doji away from walls -> follows trend_bias (BEARISH -> RED)
    with patch.object(va, "_detect_walls", return_value=(200.0, 10.0)), patch.object(
        va, "_macro_bias", return_value="BEARISH"
    ):
        r3 = va.analyze_charts(candles=c1m, candles_15m=c15m_doji_sup, spot=105.2, now_ts=1_700_002_000.0)
    assert r3["traps"]["doji"] is True and r3["projection"]["color"] == "RED"

    # Timeframe fight: BULLISH 30m vs bearish 5m/3m breakdown -> RED pullback
    c5m_bear_break = [
        {"ts": 1_700_000_000, "open": 110, "high": 112, "low": 108, "close": 109},
        {"ts": 1_700_000_300, "open": 109, "high": 109, "low": 1
