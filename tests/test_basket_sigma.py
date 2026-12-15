"""The book closes on its sigma bands: +k book sigmas in profit, -k in loss. The book's
sigma is the root sum of each position's opening risk in money."""

from __future__ import annotations

import pytest
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.model.enums import OmsType, OrderSide
from nautilus_trader.model.identifiers import PositionId, StrategyId, TraderId
from nautilus_trader.model.position import Position
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs

from till_infinity.risk.basket import book_sigma, sigma_reason


def _hold(cache, inst, f, pid: str, *, entry: float, stop: float | None):
    pos = PositionId(pid)
    order = f.market(inst.id, OrderSide.BUY, inst.make_qty(1000))
    cache.add_order(order, pos)
    order.apply(TestEventStubs.order_submitted(order))
    order.apply(TestEventStubs.order_accepted(order))
    px = inst.make_price(entry)
    fill = TestEventStubs.order_filled(order, inst, position_id=pos, last_px=px)
    order.apply(fill)
    cache.update_order(order)
    cache.add_position(Position(inst, fill), OmsType.HEDGING)
    if stop is not None:
        leg = f.stop_market(
            inst.id, OrderSide.SELL, inst.make_qty(1000), inst.make_price(stop), reduce_only=True
        )
        cache.add_order(leg, pos)
        leg.apply(TestEventStubs.order_submitted(leg))
        leg.apply(TestEventStubs.order_accepted(leg))
        cache.update_order(leg)


def test_two_independent_positions_risking_two_dollars_each_are_a_2_83_sigma_book():
    """1,000 EURUSD on a 20-pip stop risks $2. Two of them; a third with no stop adds nothing."""
    inst = TestInstrumentProvider.default_fx_ccy("EUR/USD")
    cache = Cache()
    cache.add_instrument(inst)
    f = OrderFactory(TraderId("T-1"), StrategyId("Bands-1"), TestClock())
    _hold(cache, inst, f, "P-1", entry=1.1000, stop=1.0980)
    _hold(cache, inst, f, "P-2", entry=1.1010, stop=1.0990)
    _hold(cache, inst, f, "P-3", entry=1.1020, stop=None)
    assert book_sigma(cache, cache.positions_open()) == pytest.approx(2 * 2**0.5)


@pytest.mark.parametrize(
    ("net", "closes"),
    [(+300.0, "up"), (-300.0, "down"), (+150.0, ""), (-150.0, "")],
)
def test_the_book_closes_past_k_sigma_either_way_and_not_inside(net, closes):
    """k = 2 on a $100 sigma: +$300 and -$300 close; +-$150 is inside the band (the control)."""
    reason = sigma_reason(net, 100.0, take=2.0, stop=2.0)
    assert (closes in reason) if closes else reason == ""


def test_an_unset_band_never_closes():
    assert sigma_reason(+1e9, 100.0, take=0.0, stop=0.0) == ""
    assert sigma_reason(-1e9, 100.0, take=0.0, stop=0.0) == ""
