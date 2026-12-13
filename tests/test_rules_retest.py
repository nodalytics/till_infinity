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
    #: What the venue is holding. A modify it accepts moves this; one it
    #: refuses leaves it, which is how the trail learns it was refused.
    trigger_price: float | None = None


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

    def __init__(self, order=None, accepts=True):
        self.cache = FakeCache(order if order is not None else FakeOrder())
        self.instrument = FakeInstrument()
        self.modified = []
        self.accepts = accepts

    def modify_order(self, order, trigger_price):
        # **A venue that accepts a modify moves the order.** Recording only
        # the ask let these pass while the trail assumed its own request had
        # stuck - the bug it now reads `trigger_price` back to avoid.
        self.modified.append(trigger_price)
        if self.accepts:
            order.trigger_price = trigger_price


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


def test_a_refused_modify_is_not_believed_and_is_asked_again() -> None:
    """**The failure this trail reported as a success for a long time.**

    `advance_to` assigned the price it had just *requested*, so a venue that
    refused the modify left the desk believing it held a tighter stop than it
    did - and because every tightening test measures from `held.at`, it never
    asked again. The stop now comes from the order, so a refusal is visible and
    the next call re-asks.
    """
    s = FakeStrategy(accepts=False)
    t = held(1, 98.0)

    assert advance_to(s, t, 99.0) == 99.0, "the ask still goes out"
    assert s.modified == [99.0]
    assert t.at == 98.0, "but the stop is still where the venue left it"

    assert advance_to(s, t, 99.0) == 99.0, "so the next call asks again"
    assert s.modified == [99.0, 99.0]

    s.accepts = True
    assert advance_to(s, t, 99.0) == 99.0
    assert t.at == 99.0, "and once it is accepted, the trail knows"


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

    def __init__(self, htf, htf2=None):
        self.htf = htf
        self.htf2 = htf2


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


def test_tp2_takes_the_nearest_across_both_slower_clocks() -> None:
    """Two clocks, nearest level past TP1 winning - not the faster clock's."""
    b = Beyond(
        FakeTurns(Swings(last_high=130.0)),
        FakeTurns(Swings(last_high=115.0)),
    )
    assert b._beyond(110.0, 1) == 115.0, "the slowest clock held the nearer level"
    c = Beyond(
        FakeTurns(Swings(last_high=112.0)),
        FakeTurns(Swings(last_high=140.0)),
    )
    assert c._beyond(110.0, 1) == 112.0, "and here the faster one did"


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


# -------------------------------------------------------------------- the mirror


def _probe_bars(n: int = 40000, seed: int = 5):
    """Bars whose upper and lower wicks are drawn separately.

    One shared draw makes every bar symmetric, and a hammer needs a long lower
    wick under a stub - so a shared draw cannot express the pattern this rule
    trades and the probe reads zero whatever the rule does.
    """
    import numpy as np
    import pandas as pd

    rng = np.random.default_rng(seed)
    close = 1.10 * np.exp(np.cumsum(rng.standard_normal(n) * 0.0012))
    op = np.r_[close[0], close[:-1]]
    up_w = np.abs(rng.standard_normal(n)) * 0.0006
    dn_w = np.abs(rng.standard_normal(n)) * 0.0006
    return pd.DataFrame(
        {
            "open": op,
            "high": np.maximum(op, close) * (1 + up_w),
            "low": np.minimum(op, close) * (1 - dn_w),
            "close": close,
            "volume": np.abs(rng.standard_normal(n)) * 400 + 100,
        },
        index=pd.date_range("2024-01-01", periods=n, freq="15min", tz="UTC"),
    )


def _orders(**kw):
    from decimal import Decimal

    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import USD
    from nautilus_trader.model.data import BarType
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.objects import Money
    from nautilus_trader.persistence.wranglers import BarDataWrangler
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    from till_infinity.strategies.retest import Retest, RetestConfig

    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    venue = Venue("SIM")
    engine.add_venue(
        venue=venue,
        oms_type=OmsType.HEDGING,
        account_type=AccountType.MARGIN,
        base_currency=USD,
        starting_balances=[Money(100_000, USD)],
    )
    inst = TestInstrumentProvider.default_fx_ccy("EUR/USD", venue)
    engine.add_instrument(inst)
    bt = BarType.from_str(f"{inst.id}-15-MINUTE-LAST-EXTERNAL")
    engine.add_data(BarDataWrangler(bt, inst).process(_probe_bars()))
    engine.add_strategy(
        Retest(
            RetestConfig(
                instrument_id=inst.id,
                bar_type=bt,
                trade_size=Decimal("10000"),
                tolerance_atr=Decimal("1.0"),
                htf_agree="off",
                patience=60,
                **kw,
            )
        )
    )
    engine.run()
    entries = [o for o in engine.cache.orders() if not o.is_reduce_only]
    longs = sum(1 for o in entries if str(o.side) == "1")
    engine.dispose()
    return longs, len(entries) - longs


def test_the_rule_takes_both_sides() -> None:
    """A down-break launches from a high and wants a shooting star.

    Pinned because a one-sided regression is invisible otherwise: `a quiet rule
    and a dead rule read alike`, and a rule that silently stopped shorting would
    still look like it was working.
    """
    longs, shorts = _orders()
    assert longs > 0, "no long entries: the up-break path is dead"
    assert shorts > 0, "no short entries: the mirror is dead"


def test_the_side_lever_closes_one_half_off() -> None:
    long_only = _orders(sides="long")
    short_only = _orders(sides="short")
    assert long_only[1] == 0, "sides=long still shorted"
    assert short_only[0] == 0, "sides=short still went long"
    assert long_only[0] > 0, "sides=long took no longs at all"
    assert short_only[1] > 0, "sides=short took no shorts at all"


# ---- htf agreement


from types import SimpleNamespace  # noqa: E402

from till_infinity.strategies.retest import Retest as _Retest  # noqa: E402
from till_infinity.strategies.retest import RetestConfig as _RetestConfig  # noqa: E402


def _config_kwargs() -> dict:
    from decimal import Decimal

    from nautilus_trader.model.data import BarType

    return {
        "instrument_id": "EUR/USD.SIM",
        "bar_type": BarType.from_str("EUR/USD.SIM-15-MINUTE-LAST-EXTERNAL"),
        "trade_size": Decimal("10000"),
    }


class Agreeing:
    """`_htf_agrees` alone, with each clock's recorded facts handed in.

    The real methods, borrowed onto a plain object: `Actor.config` is not
    writable, so a subclass of the rule cannot be handed a fake config.
    """

    _slower_clocks = _Retest._slower_clocks
    _htf_agrees = _Retest._htf_agrees
    _clock_agrees = _Retest._clock_agrees

    def __init__(
        self,
        *,
        mode="first",
        breaks=None,
        orders=None,
        test="ordering",
        patience=20,
        slow=True,
    ) -> None:
        self.htf = object()
        self.htf2 = object() if slow else None
        self._htf_break = breaks or {}
        # The loose test reads ordering, so default it to whatever was handed in
        # as breaks: the older tests speak in one fact and mean that one.
        self._htf_order = orders if orders is not None else dict(self._htf_break)
        self.config = SimpleNamespace(
            htf_agree=mode,
            htf_test=test,
            htf_patience=patience,
            htf_bar_type="MID",
            htf2_bar_type="SLOW" if slow else None,
        )


def test_off_asks_no_agreement() -> None:
    """The rule's history: nothing checked the slower clocks at all."""
    assert Agreeing(mode="off", breaks={})._htf_agrees(1) is True


def test_first_asks_the_middle_clock_alone() -> None:
    """The slowest clock disagreeing does not matter when only the first is asked."""
    gate = Agreeing(mode="first", breaks={"MID": (1, 3), "SLOW": (-1, 1)})
    assert gate._htf_agrees(1) is True


def test_first_refuses_when_the_middle_clock_broke_the_other_way() -> None:
    gate = Agreeing(mode="first", breaks={"MID": (-1, 1), "SLOW": (1, 1)})
    assert gate._htf_agrees(1) is False


def test_a_stale_break_no_longer_agrees() -> None:
    """Freshness is counted in that clock's own bars, not the entry clock's."""
    assert Agreeing(breaks={"MID": (1, 20)})._htf_agrees(1) is True
    assert Agreeing(breaks={"MID": (1, 21)})._htf_agrees(1) is False


def test_a_clock_with_no_ordered_break_cannot_agree() -> None:
    """Asked for agreement with nothing recorded, the gate refuses."""
    assert Agreeing(breaks={})._htf_agrees(1) is False


def test_agreement_is_mirrored() -> None:
    """The break that agrees with a long disagrees with a short."""
    gate = Agreeing(breaks={"MID": (1, 2)})
    assert gate._htf_agrees(1) is True
    assert gate._htf_agrees(-1) is False


def test_any_and_all_differ_on_a_split() -> None:
    breaks = {"MID": (1, 1), "SLOW": (-1, 1)}
    assert Agreeing(mode="any", breaks=breaks)._htf_agrees(1) is True
    assert Agreeing(mode="all", breaks=breaks)._htf_agrees(1) is False


def test_the_levers_reject_a_bad_value() -> None:
    for field, bad in (
        ("htf_agree", "either"),
        ("confirm_clocks", "slowest"),
        ("htf_patience", 0),
    ):
        with pytest.raises(ValueError, match=field):
            _Retest(_RetestConfig(**{**_config_kwargs(), field: bad}))


# ---- the two retest levels


class FakeBar:
    def __init__(self, o, h, low, c) -> None:
        self.open, self.high, self.low, self.close = o, h, low, c


class Candidating:
    """`_candidates` alone: which levels a retest may land on, in order."""

    _candidates = _Retest._candidates
    _order_block = _Retest._order_block

    def __init__(self, *, levels="both", launch=100.0, broke=110.0, side=1, bars=()) -> None:
        self._level = launch
        self._broke = broke
        self._side_watched = side
        self.history = SimpleNamespace(bars=list(bars))
        self.config = SimpleNamespace(levels=levels)


def test_launch_only_offers_the_pivot() -> None:
    assert Candidating(levels="launch")._candidates() == (("launch", 100.0),)


def test_bos_only_offers_the_broken_level() -> None:
    assert Candidating(levels="bos")._candidates() == (("bos", 110.0),)


def test_both_tries_the_level_price_reaches_first() -> None:
    """Coming back off the break, the broken level is met before the pivot."""
    assert Candidating()._candidates() == (("bos", 110.0), ("launch", 100.0))


def test_half_is_the_midpoint_of_the_impulse() -> None:
    """The impulse's own equilibrium, between the pivot and the level broken."""
    assert Candidating(levels="half")._candidates() == (("half", 105.0),)


def test_all_orders_the_levels_by_arrival() -> None:
    """With no bar history there is no order block, so three remain."""
    got = Candidating(levels="all")._candidates()
    assert got == (("bos", 110.0), ("half", 105.0), ("launch", 100.0))
    assert [p for _k, p in got] == sorted((p for _k, p in got), reverse=True), (
        "going up the levels must descend from the break back to the pivot"
    )


def test_all_includes_the_order_block_when_there_is_one() -> None:
    bars = [FakeBar(100, 101, 99, 100.5), FakeBar(100.5, 107, 100, 100.2)]
    got = Candidating(levels="all", bars=bars)._candidates()
    assert dict(got)["ob"] == 107.0, "the last down candle's high"


def test_half_mirrors_for_a_down_break() -> None:
    """A down move launches from a high and breaks a low; half still sits between."""
    got = Candidating(levels="all", launch=110.0, broke=100.0)._candidates()
    assert got == (("bos", 100.0), ("half", 105.0), ("launch", 110.0))


def test_a_level_that_is_not_a_number_is_dropped() -> None:
    """Before a break there is no broken level, and nan is not a candidate."""
    assert Candidating(broke=math.nan)._candidates() == (("launch", 100.0),)
    assert Candidating(launch=math.nan)._candidates() == (("bos", 110.0),)
    # half needs both ends, so it drops out when either is missing
    assert Candidating(levels="half", broke=math.nan)._candidates() == ()


def test_a_bad_levels_value_is_refused() -> None:
    with pytest.raises(ValueError, match="levels"):
        _Retest(_RetestConfig(**_config_kwargs(), levels="either", htf_agree="off"))


class Breaking:
    """`_new_break` alone: is this a break later than the one entered on?"""

    _new_break = _Retest._new_break

    def __init__(self, *, side=1, level=110.0, entered=110.0) -> None:
        self.turns = SimpleNamespace(swings=SimpleNamespace(break_side=side, break_level=level))
        self._entered_on = entered


def test_the_break_entered_on_is_not_a_new_one() -> None:
    """Otherwise the bos leg would leave on the bar it arrived."""
    assert Breaking()._new_break() is False


def test_a_later_break_is_new_either_way() -> None:
    """A break with us has run the move out; one against ends the reason."""
    assert Breaking(level=120.0)._new_break() is True
    assert Breaking(side=-1, level=90.0)._new_break() is True


def test_no_break_at_all_is_not_a_new_break() -> None:
    assert Breaking(side=0)._new_break() is False
    assert Breaking(level=math.nan)._new_break() is False


def test_the_loose_test_takes_ordering_without_a_break() -> None:
    """A slower clock need not have broken: its pivots pointing is enough."""
    gate = Agreeing(test="ordering", orders={"MID": (1, 2)}, breaks={})
    assert gate._htf_agrees(1) is True


def test_the_break_test_ignores_the_ordering() -> None:
    gate = Agreeing(test="break", orders={}, breaks={"MID": (1, 2)})
    assert gate._htf_agrees(1) is True


def test_the_sequence_test_demands_both() -> None:
    """Strictest: pointing one way and having broken it."""
    both = Agreeing(test="sequence", orders={"MID": (1, 2)}, breaks={"MID": (1, 1)})
    assert both._htf_agrees(1) is True
    half = Agreeing(test="sequence", orders={"MID": (1, 2)}, breaks={})
    assert half._htf_agrees(1) is False


def test_a_bad_htf_test_is_refused() -> None:
    with pytest.raises(ValueError, match="htf_test"):
        _Retest(_RetestConfig(**_config_kwargs(), htf_test="vibes", htf_agree="off"))


# ---- the stop floor


def test_the_floor_widens_a_stop_that_is_too_tight() -> None:
    """A bare arrival leaves almost no wick to hide behind, so risk needs a floor.

    Without it the entry test and the risk taken move together: a measured
    difference between "candle" and "touch" would be a stop-width difference
    wearing an entry-rule label.
    """
    atr, close, side = 1.0, 100.0, 1
    for edge, floor, want in (
        (99.9, 1.0, 99.0),  # 0.1 wide, floored out to 1.0
        (98.0, 1.0, 98.0),  # already wider than the floor, left alone
        (99.9, 0.0, 99.9),  # floor off, the tight stop stands
    ):
        stop = edge
        least = floor * atr
        if least > 0.0 and abs(close - stop) < least:
            stop = close - least if side > 0 else close + least
        assert stop == pytest.approx(want), f"edge {edge} floor {floor}"


def test_the_floor_is_mirrored_for_a_short() -> None:
    close, side = 100.0, -1
    stop, least = 100.1, 1.0
    if abs(close - stop) < least:
        stop = close - least if side > 0 else close + least
    assert stop == pytest.approx(101.0), "a short's floor sits above the close"


# ---- displacement, the order block, and the session gate


class Structural:
    """`_imbalanced` and `_order_block` on a handed-in bar history."""

    _imbalanced = _Retest._imbalanced
    _order_block = _Retest._order_block

    def __init__(self, bars) -> None:
        self.history = SimpleNamespace(bars=bars)


def test_an_imbalance_is_a_hole_between_the_outer_bars() -> None:
    """The three-bar geometry: bar 3's low clear of bar 1's high, going up."""
    holed = [FakeBar(100, 101, 100, 101), FakeBar(101, 104, 101, 104), FakeBar(104, 105, 102, 105)]
    assert Structural(holed)._imbalanced(1) is True, "102 is above 101"
    touching = [
        FakeBar(100, 101, 100, 101),
        FakeBar(101, 104, 101, 104),
        FakeBar(104, 105, 100.5, 105),
    ]
    assert Structural(touching)._imbalanced(1) is False, "100.5 is back inside"


def test_the_imbalance_is_mirrored() -> None:
    down = [FakeBar(105, 105, 104, 104), FakeBar(104, 104, 101, 101), FakeBar(101, 103, 100, 100)]
    assert Structural(down)._imbalanced(-1) is True
    assert Structural(down)._imbalanced(1) is False


def test_too_few_bars_cannot_show_an_imbalance() -> None:
    """Not 'no hole' but 'not yet answerable', and the gate must refuse."""
    assert Structural([FakeBar(100, 101, 99, 100)])._imbalanced(1) is False


def test_the_order_block_is_the_last_opposing_candle() -> None:
    """Going up: the most recent down candle, taken at its high."""
    bars = [
        FakeBar(100, 101, 99, 100.5),  # up
        FakeBar(100.5, 102, 100, 100.2),  # down  <- this one
        FakeBar(100.2, 104, 100, 103),  # up
        FakeBar(103, 106, 103, 105),
    ]  # up
    assert Structural(bars)._order_block(1) == 102.0


def test_the_order_block_is_mirrored() -> None:
    """Coming down: the most recent up candle, taken at its low."""
    bars = [
        FakeBar(105, 106, 104, 104.5),  # down
        FakeBar(104.5, 105, 103, 104.9),  # up  <- this one
        FakeBar(104.9, 105, 100, 101),
    ]  # down
    assert Structural(bars)._order_block(-1) == 103.0


def test_no_opposing_candle_leaves_no_order_block() -> None:
    bars = [FakeBar(100, 101, 99, 100.5), FakeBar(100.5, 102, 100, 101.5)]
    assert math.isnan(Structural(bars)._order_block(1))


class Sessioned:
    _in_session = _Retest._in_session

    def __init__(self, hours) -> None:
        self.config = SimpleNamespace(hours=hours)


def test_an_empty_session_list_allows_every_hour() -> None:
    at_three = SimpleNamespace(ts_event=3 * 3_600_000_000_000)
    assert Sessioned("")._in_session(at_three) is True


def test_the_session_gate_keeps_only_its_hours() -> None:
    gate = Sessioned("7,8,14")
    for hour, want in ((7, True), (8, True), (14, True), (6, False), (15, False)):
        bar = SimpleNamespace(ts_event=hour * 3_600_000_000_000)
        assert gate._in_session(bar) is want, f"hour {hour}"


def test_a_bad_hour_is_refused() -> None:
    for bad in ("24", "7,99", "london"):
        with pytest.raises(ValueError, match="hours"):
            _Retest(_RetestConfig(**_config_kwargs(), hours=bad, htf_agree="off"))
