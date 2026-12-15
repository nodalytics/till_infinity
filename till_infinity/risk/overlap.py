"""One bet per instrument and direction across the whole book.

Two desks taking the same side of the same instrument are one bet at double the
risk: `bands` on 3m and on 5m both bought silver on the 10:30 bar they share.
The first entry stands and a later one is declined, whichever rule or clock asks.
The opposite side is a different bet and is not refused here.
"""

from __future__ import annotations

import json

from nautilus_trader.model.enums import OrderSide, PositionSide

#: Where the sweeper records the bets a basket close took off: `{"<instrument>|<side>": until_ns}`.
COOLDOWN_KEY = "book.cooldown"


def cooling(cache, instrument_id, side: int, now_ns: int) -> int | None:
    """When a re-entry on this bet is allowed again, or None if it is now."""
    raw = cache.get(COOLDOWN_KEY)
    if not raw:
        return None
    until = json.loads(raw).get(f"{instrument_id}|{1 if side > 0 else -1}", 0)
    return until if until > now_ns else None


def cool(cache, bets, until_ns: int, now_ns: int) -> None:
    """Hold each `(instrument_id, side)` in `bets` off until `until_ns`; drop expired ones."""
    raw = cache.get(COOLDOWN_KEY)
    held = {k: v for k, v in (json.loads(raw) if raw else {}).items() if v > now_ns}
    for instrument_id, side in bets:
        held[f"{instrument_id}|{1 if side > 0 else -1}"] = until_ns
    cache.add(COOLDOWN_KEY, json.dumps(held).encode())


def holder(cache, instrument_id, side: int, me) -> str | None:
    """The strategy already holding or entering `side` on `instrument_id`, else None.

    `me` is the asking strategy's id; its own pending entries are not a rival.
    Reduce-only orders are stops and targets, never a bet.
    """
    want = PositionSide.LONG if side > 0 else PositionSide.SHORT
    for position in cache.positions_open(instrument_id=instrument_id):
        if position.side == want:
            return str(position.strategy_id)
    order_side = OrderSide.BUY if side > 0 else OrderSide.SELL
    for order in cache.orders(instrument_id=instrument_id):
        if order.is_closed or order.is_reduce_only or order.side != order_side:
            continue
        if order.strategy_id != me:
            return str(order.strategy_id)
    return None


def improvements(
    cache, instrument_id, side: int, *, stop: float, target: float | None, share: float = 0.25
):
    """What a declined proposal may change on the held position: `(order, field, price)`.

    Only safer or richer, never riskier: the stop only tightens, the target only
    moves out. A move counts when it is at least `share` of the position's opening
    risk (entry to its first stop), so two desks that nearly agree do not modify every bar.
    """
    want = PositionSide.LONG if side > 0 else PositionSide.SHORT
    out = []
    for position in cache.positions_open(instrument_id=instrument_id):
        if position.side != want:
            continue
        legs = [
            o
            for o in cache.orders_open(instrument_id=instrument_id)
            if o.is_reduce_only and cache.position_id(o.client_order_id) == position.id
        ]
        stops = [o for o in legs if o.order_type.name == "STOP_MARKET"]
        if not stops:
            continue
        first = (stops[0].init_event.options or {}).get("trigger_price")
        opening = abs(float(position.avg_px_open) - float(first or stops[0].trigger_price))
        if opening <= 0:
            continue
        at = float(stops[0].trigger_price)
        if side * (stop - at) >= share * opening:
            out.append((stops[0], "trigger_price", stop))
        if target is not None:
            out.extend(
                (limit, "price", target)
                for limit in legs
                if limit.order_type.name == "LIMIT"
                and side * (target - float(limit.price)) >= share * opening
            )
    return out
