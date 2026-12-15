"""A declined same-side proposal may make the held position safer or richer, never
riskier: the stop only tightens and the target only moves out, by at least a quarter
of the position's opening risk. The operator's rule once one bet per side held."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.model.enums import OmsType, OrderSide
from nautilus_trader.model.identifiers import PositionId, StrategyId, TraderId
from nautilus_trader.model.position import Position
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs

from till_infinity.strategies._exit import improve

ENTRY, STOP, TARGET = 1.1000, 1.0980, 1.1060  # long, opening risk 0.0020


def _held(*, target: bool):
    """A long EURUSD held by `Bands-EURUSD_BND_3m`, with its stop (and target) resting."""
    inst = TestInstrumentProvider.default_fx_ccy("EUR/USD")
    cache = Cache()
    cache.add_instrument(inst)
    f = OrderFactory(TraderId("T-1"), StrategyId("Bands-EURUSD_BND_3m"), TestClock())
    pid = PositionId("P-1")
    entry = f.market(inst.id, OrderSide.BUY, inst.make_qty(1000))
    cache.add_order(entry, pid)
    for event in (TestEventStubs.order_submitted(entry), TestEventStubs.order_accepted(entry)):
        entry.apply(event)
    fill = TestEventStubs.order_filled(entry, inst, position_id=pid, last_px=inst.make_price(ENTRY))
    entry.apply(fill)
    cache.update_order(entry)
    cache.add_position(Position(inst, fill), OmsType.HEDGING)
    legs = [
        f.stop_market(
            inst.id, OrderSide.SELL, inst.make_qty(1000), inst.make_price(STOP), reduce_only=True
        )
    ]
    if target:
        legs.append(
            f.limit(
                inst.id,
                OrderSide.SELL,
                inst.make_qty(1000),
                inst.make_price(TARGET),
                reduce_only=True,
            )
        )
    for leg in legs:
        cache.add_order(leg, pid)
        for event in (TestEventStubs.order_submitted(leg), TestEventStubs.order_accepted(leg)):
            leg.apply(event)
        cache.update_order(leg)
    asked: list[tuple] = []
    desk = SimpleNamespace(
        cache=cache,
        instrument=inst,
        log=SimpleNamespace(info=lambda message: None),
        modify_order=lambda order, **kw: asked.append((order.order_type.name, kw)),
    )
    return desk, inst, asked


def _moves(asked):
    return {kind: float(next(iter(kw.values()))) for kind, kw in asked}


def test_a_tighter_stop_by_a_quarter_of_the_risk_is_taken():
    desk, inst, asked = _held(target=False)
    improve(desk, inst.id, +1, stop=1.0990, target=None)  # half the opening risk tighter
    assert _moves(asked) == {"STOP_MARKET": pytest.approx(1.0990)}


@pytest.mark.parametrize("stop", [1.0970, 1.0982])
def test_a_wider_stop_or_a_marginal_one_leaves_the_position_alone(stop):
    """The control: wider would add risk the holder never took; 0.0002 is a tenth of R."""
    desk, inst, asked = _held(target=False)
    improve(desk, inst.id, +1, stop=stop, target=None)
    assert asked == []


def test_a_further_target_is_taken_and_a_nearer_one_is_not():
    desk, inst, asked = _held(target=True)
    improve(desk, inst.id, +1, stop=1.0975, target=1.1080)
    assert _moves(asked) == {"LIMIT": pytest.approx(1.1080)}
    desk, inst, asked = _held(target=True)
    improve(desk, inst.id, +1, stop=1.0975, target=1.1040)
    assert asked == []


def test_a_short_proposal_does_not_touch_a_held_long():
    desk, inst, asked = _held(target=True)
    improve(desk, inst.id, -1, stop=1.1010, target=1.0900)
    assert asked == []
