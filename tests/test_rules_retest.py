"""The retest rule's own arithmetic: the level it watches, and its exits.

The full sequence - break, retrace to the launching pivot, rejection candle
there - fires about 6 times in 40,000 random-walk bars, so a backtest cannot
exercise the target path. These tests drive that logic directly.
"""

import math

import pytest

from till_infinity.strategies._exit import Trailing, advance_to


class FakeOrder:
    is_open = True


class FakeCache:
    def __init__(self, order):
        self._order = order

    def order(self, _id):
        return self._order


class FakeInstrument:
    @staticmethod
    def make_price(value):
        return value


class FakeStrategy:
    """Enough of a strategy for `advance_to`: a cache, an instrument, a modify."""

    def __init__(self, order=None):
        self.cache = FakeCache(order if order is not None else FakeOrder())
        self.instrument = FakeInstrument()
        self.modified = []

    def modify_order(self, order, trigger_price):
        self.modified.append(trigger_price)


def held(side: int, at: float) -> Trailing:
    t = Trailing()
    t.hold(order_id="X", at=at, offset=1.0, side=side, entry=100.0, arm=0.0)
    return t


def test_a_level_trail_only_ever_tightens() -> None:
    """A pivot behind the stop is refused here, not at the venue."""
    s = FakeStrategy()
    t = held(1, 98.0)
    assert advance_to(s, t, 99.0) == 99.0, "a higher level for a long is taken"
    assert t.at == 99.0
    assert advance_to(s, t, 98.5) is None, "a lower level is refused"
    assert t.at == 99.0, "and the trail still believes the tighter price"
    assert s.modified == [99.0], "only the accepted move reached the venue"


def test_a_level_trail_is_mirrored_for_a_short() -> None:
    s = FakeStrategy()
    t = held(-1, 102.0)
    assert advance_to(s, t, 101.0) == 101.0
    assert advance_to(s, t, 101.5) is None


def test_a_level_trail_forgets_a_stop_that_is_gone() -> None:
    """Modifying a filled or cancelled stop is reporting protection you lack."""

    class Gone:
        is_open = False

    s = FakeStrategy(order=Gone())
    t = held(1, 98.0)
    assert advance_to(s, t, 99.0) is None
    assert not t.live, "the trail stood down rather than retrying"
    assert s.modified == []


def test_a_level_trail_does_nothing_without_a_live_stop() -> None:
    s = FakeStrategy()
    assert advance_to(s, Trailing(), 99.0) is None


# ------------------------------------------------------------------ TP2 choice


class Swings:
    def __init__(self, **kw):
        for k in ("last_high", "prev_high", "last_low", "prev_low"):
            setattr(self, k, kw.get(k, math.nan))


class FakeTurns:
    def __init__(self, swings):
        self.swings = swings


class Beyond:
    """Just `_beyond`, bound to a stub, so the choice is tested without an engine."""

    from till_infinity.strategies.retest import Retest

    _beyond = Retest._beyond

    def __init__(self, htf):
        self.htf = htf


def test_tp2_is_the_nearest_slower_level_past_tp1() -> None:
    """Nearest, not largest: a far level is not the next one."""
    b = Beyond(FakeTurns(Swings(last_high=120.0, prev_high=112.0)))
    assert b._beyond(110.0, 1) == 112.0, "112 is nearer than 120"


def test_tp2_ignores_levels_behind_tp1() -> None:
    b = Beyond(FakeTurns(Swings(last_high=108.0, prev_high=105.0)))
    assert math.isnan(b._beyond(110.0, 1)), "nothing above: the caller takes all at TP1"


def test_tp2_is_mirrored_for_a_short() -> None:
    b = Beyond(FakeTurns(Swings(last_low=80.0, prev_low=88.0)))
    assert b._beyond(90.0, -1) == 88.0, "nearest below"


def test_tp2_is_absent_without_a_slower_clock() -> None:
    assert math.isnan(Beyond(None)._beyond(110.0, 1))


def test_tp2_is_absent_when_tp1_is_not_a_number() -> None:
    b = Beyond(FakeTurns(Swings(last_high=120.0)))
    assert math.isnan(b._beyond(math.nan, 1))


# -------------------------------------------------------------- configuration


def test_a_bad_ordering_or_wick_is_refused() -> None:
    from decimal import Decimal

    from nautilus_trader.model.data import BarType

    from till_infinity.strategies.retest import Retest, RetestConfig

    base = {
        "instrument_id": "EUR/USD.SIM",
        "bar_type": BarType.from_str("EUR/USD.SIM-15-MINUTE-LAST-EXTERNAL"),
        "trade_size": Decimal("10000"),
    }
    with pytest.raises(ValueError, match="higher, lower or either"):
        Retest(RetestConfig(**base, ordering="sideways"))
    with pytest.raises(ValueError, match="a fraction of the bar"):
        Retest(RetestConfig(**base, wick=1.5))
    with pytest.raises(ValueError, match="patience must be positive"):
        Retest(RetestConfig(**base, patience=0))
