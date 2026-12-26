"""`_spot.holding` folds only the fills it has not seen, and must equal a full refold.

A market maker's spot position never closes, and `grid_mm` asks for its holding every
second: refolding every fill cost 161us a call at 23 fills and grew with each fill.
"""

from __future__ import annotations

import random
from decimal import Decimal

from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.enums import LiquiditySide, OrderSide
from nautilus_trader.model.identifiers import ClientOrderId, PositionId, TradeId
from nautilus_trader.model.objects import Money, Price, Quantity
from nautilus_trader.model.position import Position
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from nautilus_trader.test_kit.stubs.execution import TestExecStubs

from till_infinity.strategies import _spot

INST = TestInstrumentProvider.btcusdt_binance()
BTC = INST.base_currency


def _fill(rng: random.Random, k: int, side: OrderSide):
    qty = Quantity(round(rng.uniform(0.0001, 0.01), 6), 6)
    order = TestExecStubs.limit_order(
        INST, side, quantity=qty, price=Price(50_000.0, 2), client_order_id=ClientOrderId(f"O-{k}")
    )
    coin = rng.random() < 0.5 and side == OrderSide.BUY
    fee = Money(round(float(qty) * 0.001, 8), BTC) if coin else Money(0.05, USDT)
    return TestEventStubs.order_filled(
        order,
        INST,
        trade_id=TradeId(f"T{k}"),
        position_id=PositionId("P-1"),
        last_qty=qty,
        last_px=Price(50_000.0 + k, 2),
        commission=fee,
        liquidity_side=LiquiditySide.MAKER,
    )


def _refold(position) -> Decimal:
    """The definition, over every fill: what `holding` returned before it remembered."""
    _spot._HELD.clear()
    return _spot.holding(position)


def test_folding_new_fills_equals_refolding_all():
    """Read after every fill, as `grid_mm` does each second: a dropped or doubled fill,
    or a coin fee taken twice, would move the remembered total off the refold."""
    rng = random.Random(7)
    position = Position(INST, _fill(rng, 0, OrderSide.BUY))
    _spot._HELD.clear()
    read = []
    for k in range(1, 300):
        side = OrderSide.BUY if rng.random() < 0.6 or position.is_closed else OrderSide.SELL
        if side == OrderSide.SELL and position.quantity.as_double() < 0.02:
            side = OrderSide.BUY
        position.apply(_fill(rng, k, side))
        read.append(_spot.holding(position))
        assert read[-1] == _refold(position)
        if rng.random() < 0.3:
            _spot.holding(position)
    assert len(set(read)) > 100


def test_fills_taken_out_of_the_position_refold_everything():
    """A purge takes a fill out and a new one arrives: the count is back where it was,
    so only the last fill's identity shows the total is stale. Control: before the purge."""
    rng = random.Random(11)
    first = _fill(rng, 0, OrderSide.BUY)
    position = Position(INST, first)
    for k in range(1, 20):
        position.apply(_fill(rng, k, OrderSide.BUY))
    _spot._HELD.clear()
    before = _spot.holding(position)
    assert before == _refold(position)
    _spot.holding(position)
    position.purge_events_for_order(first.client_order_id)
    position.apply(_fill(rng, 20, OrderSide.BUY))
    assert position.event_count == 20
    after = _spot.holding(position)
    assert after == _refold(position)
    assert after != before
