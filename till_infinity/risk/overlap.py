"""One bet per instrument and direction across the whole book.

Two desks taking the same side of the same instrument are one bet at double the
risk: `bands` on 3m and on 5m both bought silver on the 10:30 bar they share.
The first entry stands and a later one is declined, whichever rule or clock asks.
The opposite side is a different bet and is not refused here.
"""

from __future__ import annotations

from nautilus_trader.model.enums import OrderSide, PositionSide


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
