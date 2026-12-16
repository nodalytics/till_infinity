"""The book's momentum rule reads the market, not a constant.

`Guard.basket` closes the book once momentum has run `TRADING_BASKET_MOMENTUM`
volatility units against it, and the basket used to hand it 0.0 on every look,
so the rule could not fire whatever it was set to. These pin that the basket now
measures the momentum against what is held, and that the other rules still apply.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from nautilus_trader.cache.cache import Cache
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.objects import Price, Quantity

from till_infinity.node.config import Settings
from till_infinity.risk.basket import BasketExit, Momentum, against
from till_infinity.risk.guard import Guard

ID = InstrumentId.from_str("R_75.DERIV")
ONE_MINUTE = BarType.from_str("R_75.DERIV-1-MINUTE-LAST-EXTERNAL")
FIVE_MINUTE = BarType.from_str("R_75.DERIV-5-MINUTE-LAST-EXTERNAL")


def _bars(
    cache: Cache,
    bar_type: BarType,
    closes: list[float],
    start: int = 1,
    reaches: list[float] | None = None,
) -> None:
    """Bars closing at `closes`, each reaching its `reaches` either side (1 by default)."""
    for i, close in enumerate(closes, start):
        reach = reaches[i - start] if reaches else 1.0
        bar = Bar(
            bar_type,
            Price(close, 2),
            Price(close + reach, 2),
            Price(close - reach, 2),
            Price(close, 2),
            Quantity(1, 0),
            i * 60_000_000_000,
            i * 60_000_000_000,
        )
        cache.add_bar(bar)


def test_a_long_book_reads_a_fall_as_against_it_and_a_short_book_as_with_it():
    assert against([(1, -3.0, 1.0)]) == 3.0
    assert against([(-1, -3.0, 1.0)]) == -3.0
    assert against([]) == 0.0  # nothing held, no reading


def test_the_bigger_risk_carries_more_of_the_reading():
    # Long 3 units of risk on a rise of 1, long 1 unit on a fall of 3: (-3 + 3) / 4.
    assert against([(1, 1.0, 3.0), (1, -3.0, 1.0)]) == 0.0
    assert against([(1, 1.0, 1.0), (1, -3.0, 3.0)]) == 2.0


def test_a_falling_market_reads_negative_in_bar_ranges_and_a_second_look_adds_nothing():
    cache = Cache()
    _bars(cache, ONE_MINUTE, [100.0 - i for i in range(10)])
    momentum = Momentum()
    first = momentum.pressure(cache, ID)
    assert first is not None
    assert first < -4.0, first
    assert momentum.pressure(cache, ID) == first  # a second look adds nothing new
    _bars(cache, ONE_MINUTE, [100.0], start=11)
    assert momentum.pressure(cache, ID) > first  # a rebound is read


def test_the_book_reads_the_same_number_as_the_momentum_indicator():
    """`risk` may not import `indicators`, so the CUSUM is retyped there; this keeps the
    two from drifting apart, through bars of no range, changing ranges and a reversal."""
    from till_infinity.indicators.momentum import Cusum

    closes = [100.0, 101.5, 101.5, 99.0, 97.25, 98.0, 103.0, 102.0, 104.5, 100.0, 99.5]
    cache = Cache()
    reaches = [1.0, 3.0, 0.0, 0.5, 2.5, 1.0, 4.0, 0.25, 2.0, 1.5, 0.0]
    _bars(cache, ONE_MINUTE, closes, reaches=reaches)
    reference = Cusum(threshold=1e9, unit_span=20)
    for bar in reversed(cache.bars(ONE_MINUTE)):
        reference.handle_bar(bar)
    assert Momentum().pressure(cache, ID) == pytest.approx(reference.pressure, rel=1e-12)
    assert reference.pressure != 0.0


def test_the_shortest_cached_bars_are_read():
    cache = Cache()
    _bars(cache, FIVE_MINUTE, [100.0 + i for i in range(10)])
    _bars(cache, ONE_MINUTE, [100.0 - i for i in range(10)])
    assert Momentum().pressure(cache, ID) < 0


def test_an_instrument_with_no_bars_gives_no_reading():
    assert Momentum().pressure(Cache(), ID) is None


SIGMA = 5.0


def _judge(heat: float, push: float, path: tuple[float | None, ...] = (6.0, 1.0)) -> list[str]:
    """Looks at a long book whose net P&L follows `path` (one value a look, None for a
    look with nothing open; book sigma 5) while its instrument reads `push`. Returns
    the positions closed on the last look."""
    closed: list[str] = []
    envelope = replace(Settings.from_env().envelope(), basket_momentum=heat)
    stub = SimpleNamespace(
        looks=0,
        unpriced=0,
        closed=0,
        failed=0,
        peak_sigma=0.0,
        guard=Guard(envelope),
        _cfg=SimpleNamespace(
            cap_spreads=2.0, take_sigma=0.0, stop_sigma=0.0, momentum_arm_sigma=1.0
        ),
        _equity=lambda: 10_000.0,
        _close=lambda p: closed.append(p.id),
        log=SimpleNamespace(warning=lambda message: None),
    )
    for net in path:
        closed.clear()
        if net is None:
            BasketExit.judge(stub, [], lambda i: 1.0, sigma=SIGMA)
            continue
        position = SimpleNamespace(
            id="P-1", instrument_id=ID, is_long=True, unrealized_pnl=lambda price, n=net: n
        )
        BasketExit.judge(
            stub,
            [position],
            lambda i: 1.0,
            sigma=SIGMA,
            risk_of=lambda p: SIGMA,
            momentum_of=lambda i: push,
        )
    return closed


def test_a_book_that_has_been_a_sigma_up_closes_when_momentum_turns_hard_against_it():
    assert _judge(heat=3.0, push=-4.0, path=(6.0, 1.0)) == ["P-1"]


def test_a_book_that_has_given_its_profit_back_is_left_to_its_stops():
    """Having been up is not enough: closing at a loss is the stops' job, not this one's."""
    assert _judge(heat=3.0, push=-4.0, path=(6.0, 0.0)) == []
    assert _judge(heat=3.0, push=-4.0, path=(6.0, -3.0)) == []


def test_the_same_move_in_the_books_favour_or_inside_the_limit_leaves_it_open():
    assert _judge(heat=3.0, push=4.0) == []
    assert _judge(heat=3.0, push=-2.0) == []


def test_a_book_that_has_not_yet_won_is_left_to_its_own_stops():
    """The rule protects a profit. A book that never reached +1 sigma, losing or barely
    up, is not closed on momentum however hard it runs against it."""
    assert _judge(heat=3.0, push=-40.0, path=(-4.0, -8.0)) == []
    assert _judge(heat=3.0, push=-40.0, path=(4.9, -2.0)) == []


def test_the_arming_is_forgotten_once_the_book_is_empty():
    """A new book starts unarmed: last book's peak does not license closing this one."""
    assert _judge(heat=3.0, push=-4.0, path=(6.0, None, 1.0)) == []
    assert _judge(heat=3.0, push=-4.0, path=(6.0, 1.0)) == ["P-1"]  # the control


def test_an_unset_limit_never_closes_on_momentum():
    assert _judge(heat=0.0, push=-40.0) == []
