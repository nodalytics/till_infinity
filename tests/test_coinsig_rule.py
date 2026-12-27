"""`coinsig` in an engine: it enters on the break, holds its geometry, and its rests bind."""

from __future__ import annotations

import pytest
from _coinsig_kit import broken, ranged, run
from nautilus_trader.model.enums import OrderSide, OrderStatus, OrderType

from till_infinity.risk.coinsig.halt import BookHalt, Limits


def entries(e, side):
    return [o for o in e.cache.orders() if o.side == side and o.order_type == OrderType.MARKET
            and o.status == OrderStatus.FILLED]  # fmt: skip


def test_a_break_up_enters_long_once_with_the_stop_and_target_at_its_fractions():
    """The fill is asserted against the price the rule names: the deciding bar's close (a bar
    engine fills there). Control: the same range with no break enters nothing."""
    e, rule = run(broken(1))
    (fill,) = entries(e, OrderSide.BUY)
    px = float(fill.avg_px)
    assert px == pytest.approx(103.0, abs=0.01)
    stops = [o for o in e.cache.orders() if o.order_type == OrderType.STOP_MARKET]
    targets = [o for o in e.cache.orders() if o.order_type == OrderType.LIMIT]
    assert float(stops[0].trigger_price) == pytest.approx(px * 0.93, abs=0.01)
    assert float(targets[0].price) == pytest.approx(px * 1.09, abs=0.01)
    assert rule.counts["entries"] == 1
    assert rule.counts["breaks"] == 1
    quiet, q = run(ranged(130))
    assert entries(quiet, OrderSide.BUY) == []
    assert q.counts["breaks"] == 0


def test_a_break_down_rests_long_only_unless_shorts_are_allowed():
    """The rest is counted, so a rule that rested reads differently from one that saw nothing."""
    e, rule = run(broken(-1))
    assert entries(e, OrderSide.SELL) == []
    assert rule.counts["long_only"] == 1
    e2, rule2 = run(broken(-1), allow_short=True)
    assert len(entries(e2, OrderSide.SELL)) == 1
    assert rule2.counts["long_only"] == 0


def test_a_stop_too_tight_for_the_fee_rests_on_cost():
    e, rule = run(broken(1), stop=0.01)
    assert entries(e, OrderSide.BUY) == []
    assert rule.counts["cost"] == 1
    _, ok = run(broken(1), stop=0.03)
    assert ok.counts["cost"] == 0
    assert ok.counts["entries"] == 1


def test_a_halt_left_in_the_cache_refuses_the_break_and_its_absence_lets_it_through():
    """The halt is read from the cache, so a restart cannot lift it. Control: the same bars
    with nothing tripped enter once."""
    tripped = BookHalt(Limits())
    tripped.tripped["losers"] = "6 losers in a row"
    e, rule = run(broken(1), halt=tripped.state())
    assert entries(e, OrderSide.BUY) == []
    assert rule.counts["halted"] == 1
    _, ok = run(broken(1), halt=BookHalt(Limits()).state())
    assert ok.counts["halted"] == 0
    assert ok.counts["entries"] == 1
