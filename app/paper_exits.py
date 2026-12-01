"""Model-driven one-contract paper exits; never sends real orders."""
from __future__ import annotations

import math

from .orderbook import current_book, sweep
from .storage import Ledger


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return v if math.isfinite(v) else None


def evaluate_exit(position, market, brti, candles, book, flow, now, *, decision=None):
    """Actual observed paper bid or no resale; expiry uses official settlement.

    The initial favorable barrier is a predeclared paper exit policy. Between
    barriers, compare immediate net observed bid to updated theoretical
    continuation value. No legacy target, clock stop or fixed quote band.
    """
    if (not isinstance(position, dict) or not isinstance(market, dict)
            or position.get("ticker") != market.get("ticker")
            or position.get("side") not in ("YES", "NO")):
        return None
    close = _number(market.get("close_ts"))
    if close is None or close <= now:
        return None
    if not current_book(book, market["ticker"], now, 15):
        return None
    if not isinstance(flow, dict) or flow.get("available") is not True:
        return None
    if (not isinstance(brti, dict) or brti.get("status") != "STREAMING"
            or brti.get("authenticated_stream_verified") is not True):
        return None
    spot = _number(brti.get("latest_value_usd"))
    event = _number(brti.get("source_ts_ms"))
    receipt = _number(brti.get("axiom_received_at_ms"))
    if (spot is None or spot <= 0 or event is None or receipt is None
            or not -2 <= now-event/1000 <= 5
            or not -2 <= now-receipt/1000 <= 5):
        return None
    if decision is None:
        from .axiom_brain import decide
        decision = decide(market, brti, candles, [], book, flow, now,
                          open_side=position["side"])
    if not decision.get("forecast_available"):
        return None
    values = decision.get("paper_continuation_values")
    side = position["side"]
    value = _number(values.get(side)) if isinstance(values, dict) else None
    if value is None or not 0 <= value <= 1:
        return None
    fill = sweep(book, side, "SELL", 1.)
    bid = _number(fill.get("average_price"))
    if not fill.get("complete") or bid is None or not 0 < bid < 1:
        return None
    net = bid-Ledger.paper_fee(bid)
    rule = position.get("invalidation_rule")
    target = (_number(rule.get("barrier_usd")) if isinstance(rule, dict)
              and rule.get("type") == "MODEL_FIRST_PASSAGE"
              and rule.get("side") == side else None)
    reached = (target is not None and target > 0
               and ((side == "YES" and spot >= target)
                    or (side == "NO" and spot <= target)))
    if reached and net > 0:
        reason = "FIRST_PASSAGE_TARGET"
    elif net > value:
        reason = "MODEL_EDGE_DECAY"
    else:
        return None
    return {"exit_price": bid, "exit_reason": reason,
            "quote_received_at": book.get("received_at"),
            "net_observed_proceeds": net,
            "modeled_continuation_value": value,
            "observed_barrier_reached": reached,
            "order_placed": False, "read_only": True}
