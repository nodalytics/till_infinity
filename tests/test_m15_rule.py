"""`m15`: the stochastic fade fires once per extreme, on the faded side, at the channel's
pip geometry, and each stand-aside binds on its own condition and lets the control through.
The halt's thresholds are `test_m15_halt.py`; the last test here is it acting in an engine."""

from __future__ import annotations

from itertools import pairwise

import pytest
from nautilus_trader.model.enums import OrderSide, OrderType

from tests._m15_kit import H_NS, MONDAY, rising, run
from till_infinity.strategies.m15 import _signal
from till_infinity.strategies.m15.m15 import M15


def test_percent_k_spans_0_to_100_at_a_real_price():
    """A scale contract: the gates compare against 80 and 20, so a 0..1 output would never fire."""
    up = rising(14)
    assert _signal.percent_k([c + 5e-4 for c in up], [c - 5e-4 for c in up], up) > 95
    down = up[::-1]
    assert _signal.percent_k([c + 5e-4 for c in down], [c - 5e-4 for c in down], down) < 5


def test_an_extreme_is_faded_on_both_sides():
    assert _signal.state(85.0) == -1
    assert _signal.state(15.0) == 1
    assert _signal.state(50.0) == 0


def test_holding_an_extreme_is_one_entry_not_many():
    states = [0, -1, -1, -1, 0, -1]
    entries = [_signal.entry(a, b) for a, b in pairwise(states)]
    assert entries == [-1, 0, 0, 0, -1]


def test_the_bracket_is_150_pips_of_stop_and_100_of_target():
    stop, target = _signal.bracket(-1, 1.1000, _signal.pip("EURUSD"), 150, 100)
    assert stop == pytest.approx(1.1150)
    assert target == pytest.approx(1.0900)
    assert _signal.pip("USDJPY") == 0.01
    assert _signal.pip("XAUUSD") == 0.1


def entries(engine):
    return [o for o in engine.cache.orders() if o.order_type == OrderType.MARKET]


def test_a_rally_in_session_sells_once_with_the_stop_above_and_the_target_below():
    """Monday from 00:00 UTC: %K reaches 100 at the 14th close, 14:00, inside 07-21."""
    strategy, engine = run(rising(20))
    made = entries(engine)
    assert len(made) == 1
    assert made[0].side == OrderSide.SELL
    stops = [o for o in engine.cache.orders() if o.order_type == OrderType.STOP_MARKET]
    limits = [o for o in engine.cache.orders() if o.order_type == OrderType.LIMIT]
    named = rising(20)[13] - 0.00005  # the bid at the deciding close
    assert stops[0].trigger_price.as_double() == pytest.approx(named + 0.0150, abs=1e-6)
    assert limits[0].price.as_double() == pytest.approx(named - 0.0100, abs=1e-6)
    assert strategy.counts["entries"] == 1


def test_the_fill_is_within_half_a_spread_of_the_price_the_rule_named():
    """A bar-fed engine fills a market order at the deciding bar's mid close, not the bid the
    rule named: +0.5 pip here, half the spread, in the rule's favour for a sell."""
    _, engine = run(rising(20))
    named = rising(20)[13] - 0.00005
    gap = entries(engine)[0].avg_px - named
    assert 0.0 <= gap <= 0.00005 + 1e-9


def test_the_same_rally_off_session_is_declined_and_counted():
    """Starting 08:00 puts the 14th close at 22:00 UTC; the control above started at 00:00."""
    strategy, engine = run(rising(20), start=MONDAY + 8 * H_NS)
    assert entries(engine) == []
    assert strategy.counts["off_session"] >= 1


def test_a_wide_spread_is_declined_and_a_tight_one_is_not():
    strategy, engine = run(rising(20), spread=0.0004)
    assert entries(engine) == []
    assert strategy.counts["wide_spread"] >= 1
    _, control = run(rising(20), spread=0.0002)
    assert len(entries(control)) == 1


def test_a_second_extreme_the_same_day_is_capped():
    """Up, back to the middle, up again inside one session: two fires, one entry."""
    closes = rising(14) + [1.1070] * 3 + rising(6, start=1.1140)
    strategy, engine = run(closes, capital=1e9)
    assert strategy.counts["fires"] >= 2
    assert len(entries(engine)) == 1
    assert strategy.counts["day_cap"] + strategy.counts["held"] >= 1


def test_the_books_drawdown_flattens_the_desk_and_a_wider_budget_does_not():
    """A sell into a rally that keeps going: 3% of a 1,000 budget is 30 pips on 10,000 units."""
    strategy, engine = run(rising(25), capital=1_000.0, drawdown=0.03, day_loss=1.0)
    assert strategy.counts["flattened"] >= 1
    assert not engine.cache.positions_open()
    control, kept = run(rising(25), capital=1e9, drawdown=0.03, day_loss=1.0)
    assert control.counts["flattened"] == 0
    assert kept.cache.positions_open()


def test_the_books_realised_loss_is_summed_from_close_events():
    """Two sells stopped out; the halt's sum must equal the venue's own realised P&L, and the
    book reads it from the halt, not from `cache.positions()`."""
    up = rising(30)
    down = [up[-1] - k * 0.0010 for k in range(1, 40)]
    strategy, engine = run(up + down, capital=1e9)
    venue = sum(p.realized_pnl.as_double() for p in engine.cache.positions())
    assert len(engine.cache.positions()) == 2
    assert strategy.halt.realised == pytest.approx(venue)
    assert strategy.halt.realised < 0


class _Order:
    def __init__(self, reduce_only: bool) -> None:
        self.is_reduce_only = reduce_only


class _Cache:
    def __init__(self, positions: int, orders: list[_Order]) -> None:
        self.n, self.orders = positions, orders

    def positions_open(self, **_):
        return [object()] * self.n

    def orders_open(self, **_):
        return self.orders


class _Desk:
    """Only what `M15.holding` reads."""

    def __init__(self, positions: int, orders: list[_Order]) -> None:
        self.cache = _Cache(positions, orders)
        self.config = type("C", (), {"instrument_id": None})()
        self.id = None


def test_a_working_entry_counts_as_holding_and_its_protective_legs_do_not():
    """An entry sent and not yet filled is already the bet; reading positions alone let a
    second entry through while the first was in flight."""
    assert M15.holding(_Desk(0, [_Order(reduce_only=False)])) == 1
    assert M15.holding(_Desk(0, [_Order(reduce_only=True), _Order(reduce_only=True)])) == 0
    assert M15.holding(_Desk(1, [_Order(reduce_only=True)])) == 1
