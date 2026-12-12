"""The CRT rule's own arithmetic: the sweep it reads, its gates, its exits.

The sweep-and-reclaim fires on about a third of bars, so the engine probe at
the bottom can exercise the whole path - but the direction mapping and the
invalidation are decided in two functions, and those are driven directly here.
"""

import math
from collections import Counter
from types import SimpleNamespace

import pytest

from till_infinity.strategies._exit import Trailing
from till_infinity.strategies.crt import COUNTS, Box
from till_infinity.strategies.crt import Crt as _Crt
from till_infinity.strategies.crt import CrtConfig as _CrtConfig


def _config_kwargs() -> dict:
    from decimal import Decimal

    from nautilus_trader.model.data import BarType

    return {
        "instrument_id": "EUR/USD.SIM",
        "bar_type": BarType.from_str("EUR/USD.SIM-15-MINUTE-LAST-EXTERNAL"),
        "trade_size": Decimal("10000"),
    }


def bar(high: float, low: float, close: float, when: float = 0.0) -> SimpleNamespace:
    """A bar as the sweep test reads one: three prices and a timestamp."""
    return SimpleNamespace(high=high, low=low, close=close, ts_event=when * 1e9)


class Reclaiming:
    """`_reclaimed` alone, with the levers handed in.

    The real method, borrowed onto a plain object: `Actor.config` is not
    writable, so a subclass of the rule cannot be handed a fake config.
    """

    _reclaimed = _Crt._reclaimed
    _refuse = _Crt._refuse

    def __init__(self, **levers) -> None:
        self.counts = dict.fromkeys(COUNTS, 0)
        base = {
            "least_sweep_atr": 0.0,
            "least_range_atr": 0.0,
            "tolerance_atr": 0.0,
            "outside": "refuse",
        }
        base.update(levers)
        self.config = SimpleNamespace(**base)


BOX = Box(high=110.0, low=100.0, key=1)


def test_a_sweep_of_the_low_closing_back_inside_is_a_long() -> None:
    """Bullish CRT: candle 2 dips under CRL and reclaims it, so the aim is up."""
    r = Reclaiming()
    assert r._reclaimed(bar(high=106.0, low=98.0, close=103.0), BOX, 1.0) == 1
    assert r.counts["swept"] == 1, "the poke past the edge was counted"
    assert r.counts["closed_outside"] == 0


def test_a_sweep_of_the_high_closing_back_inside_is_a_short() -> None:
    r = Reclaiming()
    assert r._reclaimed(bar(high=113.0, low=104.0, close=107.0), BOX, 1.0) == -1


def test_a_candle_that_closes_outside_the_box_is_refused() -> None:
    """**The invalidation.** A pierce that closes beyond the edge is
    continuation, and taking it would make this a breakout rule."""
    r = Reclaiming()
    assert r._reclaimed(bar(high=104.0, low=97.0, close=99.0), BOX, 1.0) is None
    assert r.counts["swept"] == 1, "the sweep was seen"
    assert r.counts["closed_outside"] == 1, "and refused for closing below CRL"
    assert r._reclaimed(bar(high=113.0, low=106.0, close=112.0), BOX, 1.0) is None
    assert r.counts["closed_outside"] == 2, "the mirror, closing above CRH"


def test_a_bar_inside_the_box_is_not_a_sweep() -> None:
    """The control: without a pierce there is no setup and nothing is counted."""
    r = Reclaiming()
    assert r._reclaimed(bar(high=108.0, low=102.0, close=105.0), BOX, 1.0) is None
    assert r.counts["swept"] == 0
    assert r.counts["filtered"] == 0


def test_an_outside_candle_names_no_direction_and_is_refused() -> None:
    """It purges both edges at once, so the default declines rather than guess."""
    r = Reclaiming()
    assert r._reclaimed(bar(high=112.0, low=98.0, close=105.0), BOX, 1.0) is None
    assert r.counts["both_edges"] == 1
    assert r.counts["filtered"] == 1


def test_the_deeper_lever_aims_away_from_the_further_purge() -> None:
    """The opt-in reading of an outside candle, and it is a reading not a fact."""
    deep_low = Reclaiming(outside="deeper")
    assert deep_low._reclaimed(bar(high=111.0, low=95.0, close=105.0), BOX, 1.0) == 1
    deep_high = Reclaiming(outside="deeper")
    assert deep_high._reclaimed(bar(high=115.0, low=99.0, close=105.0), BOX, 1.0) == -1


def test_a_shallow_poke_is_not_a_sweep_once_depth_is_asked_for() -> None:
    """With a control: the same bar pierced deeper does fire."""
    shallow = Reclaiming(least_sweep_atr=1.0)
    assert shallow._reclaimed(bar(high=106.0, low=99.5, close=103.0), BOX, 1.0) is None
    assert shallow.counts["swept"] == 0, "a 0.5 ATR poke is not a 1.0 ATR sweep"
    deep = Reclaiming(least_sweep_atr=1.0)
    assert deep._reclaimed(bar(high=106.0, low=98.0, close=103.0), BOX, 1.0) == 1


def test_a_tolerance_admits_a_close_just_beyond_the_edge() -> None:
    """The lever's cost, stated as a test: it readmits what 0 refuses."""
    exact = Reclaiming()
    assert exact._reclaimed(bar(high=104.0, low=97.0, close=99.5), BOX, 1.0) is None
    loose = Reclaiming(tolerance_atr=1.0)
    assert loose._reclaimed(bar(high=104.0, low=97.0, close=99.5), BOX, 1.0) == 1


def test_a_box_below_the_height_floor_is_refused() -> None:
    """With a control: the same floor passes a box that clears it."""
    small = Reclaiming(least_range_atr=2.0)
    thin = Box(high=100.5, low=100.0)
    assert small._reclaimed(bar(high=100.4, low=99.0, close=100.2), thin, 1.0) is None
    assert small.counts["filtered"] == 1
    big = Reclaiming(least_range_atr=2.0)
    assert big._reclaimed(bar(high=106.0, low=98.0, close=103.0), BOX, 1.0) == 1


# ------------------------------------------------------------------- the box


def test_the_box_states_its_equilibrium_and_its_height() -> None:
    """The 50% level is the first target, so it is arithmetic worth pinning."""
    assert BOX.mid == 105.0
    assert BOX.height == 10.0


# ----------------------------------------------------------------- the gates


class Gating:
    """`_gates` alone: which optional filter declines a settled setup."""

    _gates = _Crt._gates
    _in_session = _Crt._in_session
    _at_level = _Crt._at_level

    def __init__(self, *, sessions=(), turns=None, admits=True, **levers) -> None:
        self._sessions = frozenset(sessions)
        self.turns = turns
        self.activity = SimpleNamespace(admits=lambda: admits)
        base = {"sides": "both", "past_mid": False, "at_level_atr": 0.0}
        base.update(levers)
        self.config = SimpleNamespace(**base)


def test_no_filter_is_on_by_default() -> None:
    """The control for every gate below: the bare rule declines nothing."""
    assert Gating()._gates(bar(106.0, 98.0, 103.0), 1, BOX, 1.0) == ""


def test_the_sides_lever_closes_one_direction() -> None:
    long_only = Gating(sides="long")
    assert long_only._gates(bar(113.0, 104.0, 107.0), -1, BOX, 1.0) == "side_closed"
    assert long_only._gates(bar(106.0, 98.0, 103.0), 1, BOX, 1.0) == ""
    short_only = Gating(sides="short")
    assert short_only._gates(bar(106.0, 98.0, 103.0), 1, BOX, 1.0) == "side_closed"


def test_past_mid_refuses_a_reclaim_that_stopped_short_of_equilibrium() -> None:
    gate = Gating(past_mid=True)
    assert gate._gates(bar(106.0, 98.0, 103.0), 1, BOX, 1.0) == "short_of_mid"
    assert gate._gates(bar(108.0, 98.0, 107.0), 1, BOX, 1.0) == "", "past the mid, taken"


def test_the_session_filter_reads_the_bar_and_is_off_when_empty() -> None:
    """09:00 UTC is london by `pivots.SESSION_HOURS`, 23:00 is sydney."""
    nine, eleven_pm = 9 * 3600.0, 23 * 3600.0
    london = Gating(sessions=("london",))
    assert london._gates(bar(106.0, 98.0, 103.0, when=nine), 1, BOX, 1.0) == ""
    assert london._gates(bar(106.0, 98.0, 103.0, when=eleven_pm), 1, BOX, 1.0) == "out_of_session"
    assert Gating()._gates(bar(106.0, 98.0, 103.0, when=eleven_pm), 1, BOX, 1.0) == ""


def test_the_level_filter_refuses_before_a_pivot_exists() -> None:
    """A gate that cannot answer must refuse, not pass - but it must also pass
    something, or "it refuses 40%" and "it refuses everything" read alike."""
    cold = Gating(at_level_atr=0.5, turns=SimpleNamespace(initialized=False))
    assert cold._gates(bar(106.0, 98.0, 103.0), 1, BOX, 1.0) == "not_at_a_level"
    swings = SimpleNamespace(
        last_low=98.2, prev_low=math.nan, last_high=math.nan, prev_high=math.nan
    )
    warm = Gating(at_level_atr=0.5, turns=SimpleNamespace(initialized=True, swings=swings))
    assert warm._gates(bar(106.0, 98.0, 103.0), 1, BOX, 1.0) == ""
    far = SimpleNamespace(last_low=90.0, prev_low=math.nan, last_high=math.nan, prev_high=math.nan)
    away = Gating(at_level_atr=0.5, turns=SimpleNamespace(initialized=True, swings=far))
    assert away._gates(bar(106.0, 98.0, 103.0), 1, BOX, 1.0) == "not_at_a_level"


def test_the_level_filter_reads_lows_for_a_long_and_highs_for_a_short() -> None:
    """A bullish sweep swept a low, so a pivot high nearby does not vouch for it."""
    swings = SimpleNamespace(
        last_low=math.nan, prev_low=math.nan, last_high=112.9, prev_high=math.nan
    )
    gate = Gating(at_level_atr=0.5, turns=SimpleNamespace(initialized=True, swings=swings))
    assert gate._gates(bar(113.0, 104.0, 107.0), -1, BOX, 1.0) == ""
    assert gate._gates(bar(106.0, 98.0, 103.0), 1, BOX, 1.0) == "not_at_a_level"


def test_a_quiet_bar_is_declined_when_an_activity_floor_is_set() -> None:
    assert Gating(admits=False)._gates(bar(106.0, 98.0, 103.0), 1, BOX, 1.0) == "too_quiet"


# --------------------------------------------------------------- the geometry


def test_the_stop_sits_beyond_the_sweep_not_beyond_the_box() -> None:
    """**The sweep's extreme is what says the reclaim failed.** A stop at the
    box edge would sit inside the wick that is the reason for the trade."""
    stop, _, _ = _Crt._plan(1, 103.0, 98.0, BOX, 0.5)
    assert stop == 97.5, "half a unit below the swept low, not below CRL"
    stop, _, _ = _Crt._plan(-1, 107.0, 113.0, BOX, 0.5)
    assert stop == 113.5


def test_the_far_edge_is_the_target_and_it_mirrors() -> None:
    assert _Crt._plan(1, 103.0, 98.0, BOX, 0.0)[2] == BOX.high
    assert _Crt._plan(-1, 107.0, 113.0, BOX, 0.0)[2] == BOX.low


def test_the_mid_is_the_first_target_only_when_it_is_still_ahead() -> None:
    """A purge usually closes past the mid, and a target behind price is one
    the next bar takes for free."""
    assert _Crt._plan(1, 103.0, 98.0, BOX, 0.0)[1] == 105.0
    assert math.isnan(_Crt._plan(1, 107.0, 98.0, BOX, 0.0)[1]), "already past the mid"
    assert _Crt._plan(-1, 107.0, 113.0, BOX, 0.0)[1] == 105.0
    assert math.isnan(_Crt._plan(-1, 103.0, 113.0, BOX, 0.0)[1])


# ------------------------------------------------------------------ the exits


class Managing:
    """`_manage` alone, with the trail recorded instead of sent."""

    _manage = _Crt._manage

    def __init__(self, *, side=1, mid=105.0, target=110.0, **levers) -> None:
        base = {"first_share": 0.5, "trail_to_mid": True, "trail_atr": 0.0, "distribute_within": 0}
        base.update(levers)
        self.config = SimpleNamespace(**base)
        self.counts = dict.fromkeys(COUNTS, 0)
        self.instrument = SimpleNamespace(price_increment=0.00001)
        self._trailing = None
        self._side = side
        self._mid = mid
        self._tp2 = target
        self._took_first = False
        self._since_entry = 0
        self._position_id = None

    def _take(self, share, why):
        self.counts[why] = self.counts.get(why, 0) + 1


@pytest.fixture
def trails(monkeypatch):
    """Where `_manage` asked the stop to go, instead of a venue call."""
    asked = []
    monkeypatch.setattr(
        "till_infinity.strategies.crt.advance_to",
        lambda strategy, held, want, close=None: asked.append(want),
    )
    return asked


def test_the_mid_trail_waits_for_a_close_past_the_mid(trails) -> None:
    """**A stop in the market is rejected by the venue.** A bar that wicked
    through the mid and closed back would put it on the wrong side."""
    held = Managing(side=-1, mid=105.0, target=100.0)
    held._manage(bar(high=108.0, low=104.0, close=106.0))
    assert trails == [], "the mid was touched and given back, so no trail was asked for"
    assert held.counts["tp1"] == 1, "the partial still went, which is what reached it"
    held._manage(bar(high=106.0, low=103.0, close=104.0))
    assert trails == [105.0], "closed past the mid, so the stop moved to it"


def test_the_mid_trail_is_mirrored_for_a_long(trails) -> None:
    held = Managing(side=1, mid=105.0, target=110.0)
    held._manage(bar(high=106.0, low=104.0, close=104.5))
    assert trails == []
    held._manage(bar(high=107.0, low=104.0, close=106.0))
    assert trails == [105.0]


def test_the_far_edge_closes_the_rest(trails) -> None:
    held = Managing(side=1, mid=105.0, target=110.0)
    held._manage(bar(high=110.0, low=104.0, close=109.0))
    assert held.counts["tp1"] == 1, "the mid was passed on the way"
    assert held.counts["tp2"] == 1, "and the far edge took the rest"


def test_the_timeout_closes_a_trade_that_went_nowhere(trails) -> None:
    """With a control: the same bars with the timeout off hold the trade."""
    held = Managing(side=1, mid=105.0, target=110.0, distribute_within=2)
    held._manage(bar(high=104.0, low=103.0, close=103.5))
    assert held.counts["stale"] == 0, "one bar is not three"
    held._manage(bar(high=104.0, low=103.0, close=103.5))
    assert held.counts["stale"] == 1
    patient = Managing(side=1, mid=105.0, target=110.0, distribute_within=0)
    for _ in range(5):
        patient._manage(bar(high=104.0, low=103.0, close=103.5))
    assert patient.counts["stale"] == 0, "0 means never time a trade out"


# --------------------------------------------------------------- the levers


def test_a_bad_lever_is_refused_at_construction() -> None:
    for field, bad in (
        ("sides", "sideways"),
        ("outside", "guess"),
        ("first_share", 0.0),
        ("distribute_within", -1),
        ("least_sweep_atr", -0.5),
        ("sessions", "lunch"),
    ):
        with pytest.raises(ValueError, match=field):
            _Crt(_CrtConfig(**{**_config_kwargs(), field: bad}))


def test_the_box_clock_may_not_be_the_entry_clock() -> None:
    """**A box that never arrives is a rule with no setups.** The slower
    clock's bars refresh it, so naming the entry clock leaves it empty."""
    kwargs = _config_kwargs()
    with pytest.raises(ValueError, match="slower clock"):
        _Crt(_CrtConfig(**kwargs, range_bar_type=kwargs["bar_type"]))


def test_a_slower_box_clock_is_accepted() -> None:
    """The control for the check above: a genuinely slower clock constructs."""
    from nautilus_trader.model.data import BarType

    rule = _Crt(
        _CrtConfig(
            **_config_kwargs(),
            range_bar_type=BarType.from_str("EUR/USD.SIM-4-HOUR-LAST-EXTERNAL"),
        )
    )
    assert rule.counts == dict.fromkeys(COUNTS, 0), "a fresh rule counts nothing"


# --------------------------------------------------------- a refused entry


class Refusing:
    """`on_order_denied` alone: what a refused order leaves behind."""

    on_order_denied = _Crt.on_order_denied
    on_order_rejected = _Crt.on_order_rejected
    _clear_trade = _Crt._clear_trade

    def __init__(self, *, position=None) -> None:
        self.log = SimpleNamespace(warning=lambda _message: None)
        self._side = 1
        self._mid = 105.0
        self._tp1 = 105.0
        self._tp2 = 110.0
        self._took_first = False
        self._since_entry = 2
        self._position_id = position
        self._trailing = Trailing()
        self._trailing.hold(order_id="X", at=97.0, offset=1.0, side=1)


def test_a_denied_entry_stands_the_rule_down() -> None:
    """**Without this the rule waits for a fill that never comes.** It took one
    setup in 10,311 bars and read exactly like a rule with no setups."""
    rule = Refusing()
    rule.on_order_denied(SimpleNamespace(reason="MIN"))
    assert rule._side == 0, "the rule is still holding a trade it never opened"
    assert not rule._trailing.live, "and still trailing a stop that does not exist"


def test_a_rejection_after_the_position_opened_leaves_the_trade_alone() -> None:
    """The control: a refused *leg* is not a refused entry, and the position is
    real - standing down there would abandon a live trade."""
    rule = Refusing(position="P-1")
    rule.on_order_rejected(SimpleNamespace(reason="X"))
    assert rule._side == 1, "a live trade was cleared by a leg's rejection"


# ----------------------------------------------------------- the engine probe


def _probe_bars(n: int = 6000, seed: int = 7):
    """Bars whose upper and lower wicks are drawn separately.

    One shared draw makes every bar symmetric, and a sweep is a one-sided
    excursion - so a shared draw would understate the pattern this rule reads.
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


def _run(**kw):
    """One engine run, returning the rule's counters and its entry orders.

    `log_level` rather than `bypass_logging`: a handler raising on every bar is
    swallowed by `@guarded` and reads exactly like a rule with no setups.
    """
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

    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(log_level="ERROR"))
    )
    venue = Venue("SIM")
    engine.add_venue(
        venue=venue,
        oms_type=OmsType.HEDGING,
        account_type=AccountType.MARGIN,
        base_currency=USD,
        starting_balances=[Money(1_000_000, USD)],
    )
    inst = TestInstrumentProvider.default_fx_ccy("EUR/USD", venue)
    engine.add_instrument(inst)
    bar_type = BarType.from_str(f"{inst.id}-15-MINUTE-LAST-EXTERNAL")
    engine.add_data(BarDataWrangler(bar_type, inst).process(_probe_bars()))
    rule = _Crt(
        _CrtConfig(instrument_id=inst.id, bar_type=bar_type, trade_size=Decimal("10000"), **kw)
    )
    engine.add_strategy(rule)
    engine.run()
    counts = dict(rule.counts)
    orders = engine.cache.orders()
    entries = [o for o in orders if not o.is_reduce_only]
    longs = sum(1 for o in entries if str(o.side) == "1")
    closed = len(engine.cache.positions_closed())
    why = Counter(
        tag.split("=", 1)[1]
        for o in orders
        for tag in (o.tags or ())
        if o.is_reduce_only and tag.startswith("why=")
    )
    # **Read every count before `dispose`**: it zeroes the backtest's own.
    engine.dispose()
    return counts, longs, len(entries) - longs, closed, why


@pytest.fixture(scope="module")
def probe():
    """One engine run on the bare rule, shared by the pins that read it."""
    return _run()


def test_the_rule_is_live_in_both_directions(probe) -> None:
    """**A rule emitting nothing and a rule that is broken read alike.**

    So the counters are asserted as a chain - boxes seen, sweeps found,
    reclaims confirmed, entries taken - and each link has to be non-zero.
    """
    counts, longs, shorts, closed, _ = probe
    assert counts["boxes"] > 5000, f"the box was not read on most bars: {counts}"
    assert counts["swept"] > 0, f"no bar ever took out an edge: {counts}"
    assert counts["reclaimed"] > 0, f"no sweep ever closed back inside: {counts}"
    assert counts["entries"] > 0, f"reclaims found, no entry taken: {counts}"
    assert counts["closed_outside"] > 0, "no continuation bar was seen, so none was refused"
    assert longs > 0, "no long entries: the swept-low path is dead"
    assert shorts > 0, "no short entries: the mirror is dead"
    assert closed > 0, f"{counts['entries']} entries and no position ever closed"


def test_every_entry_came_from_a_confirmed_reclaim(probe) -> None:
    """The ordering of the chain, which a reordered gate would break."""
    counts, longs, shorts, _, _ = probe
    assert counts["swept"] <= counts["boxes"]
    assert counts["reclaimed"] <= counts["swept"]
    assert counts["entries"] <= counts["reclaimed"]
    assert counts["entries"] == longs + shorts, "an entry was counted without an order"


def test_both_exits_and_the_timeout_all_fire(probe) -> None:
    """Three paths out, and a path that never runs is not a path.

    The reasons are read off the closing orders' tags as well as the counters:
    an exit reason is only recoverable from there, so an untagged close is an
    exit nobody can query.
    """
    counts, _, _, _, why = probe
    assert counts["tp1"] > 0, "the mid was never taken"
    assert counts["tp2"] > 0, "the far edge was never reached"
    assert counts["stale"] > 0, "the three-candle timeout never ran"
    assert {"tp1", "tp2", "stale"} <= set(why), f"exits reached the venue untagged: {dict(why)}"
    patient, *_ = _run(distribute_within=0)
    assert patient["stale"] == 0, "distribute_within=0 still timed a trade out"


def test_the_sides_lever_closes_one_half_off_in_the_engine() -> None:
    long_only = _run(sides="long")
    short_only = _run(sides="short")
    assert long_only[2] == 0, "sides=long still shorted"
    assert short_only[1] == 0, "sides=short went long"
    assert long_only[1] > 0, "sides=long took no longs at all"
    assert short_only[2] > 0, "sides=short took no shorts at all"


def test_a_filter_narrows_the_book_rather_than_emptying_it(probe) -> None:
    """Each lever has to refuse some setups and admit others."""
    base = probe[0]
    deep, *_ = _run(least_sweep_atr=0.25, past_mid=True)
    assert 0 < deep["entries"] < base["entries"], (
        f"the filters took everything or nothing: {deep['entries']} of {base['entries']}"
    )
    assert deep["filtered"] > base["filtered"]
