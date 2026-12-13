"""The H4 impulse-pullback rule: its detector, its clock guard, its fills.

The arms differ only in where the entry sits, so the engine probes below are
the part that matters: a limit that fills on the signal candle's own bar, or a
barrier leg the venue refuses, would read as edge and not as a defect.
"""

import ast
import pathlib
from decimal import Decimal
from types import SimpleNamespace

import pytest
from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.config import BacktestEngineConfig, LoggingConfig
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import AccountType, OmsType, OrderSide, OrderType
from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
from nautilus_trader.model.objects import Money, Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider

from till_infinity.risk import exposure
from till_infinity.strategies import impulse_pullback
from till_infinity.strategies.impulse_pullback import (
    COUNTS,
    MARKET,
    MIDPOINT,
    Buckets,
    Candle,
    ImpulsePullback,
    ImpulsePullbackConfig,
    impulse_side,
)

VENUE = Venue("SIM")
INSTRUMENT = TestInstrumentProvider.default_fx_ccy("EUR/USD", VENUE)
FINE = BarType.from_str(f"{INSTRUMENT.id}-5-MINUTE-LAST-EXTERNAL")
#: Five-minute bars in one four-hour candle.
PER_CANDLE = 48
STEP_NS = 300 * 1_000_000_000
#: A Thursday 00:00 UTC, so the first candle starts on a bucket boundary.
START_NS = 1_600_041_600 * 1_000_000_000

QUIET = (100.0, 100.5, 99.5, 100.0)
#: Range 2.4 against a 1.0 ATR, closing at 0.958 of its range, and its low is
#: above the high of `QUIET` two candles back. So it is the signal.
IMPULSE = (101.0, 103.0, 100.6, 102.9)
#: Continuations from `IMPULSE`'s close. Its midpoint is 101.80, so `AFTER`
#: leaves a resting limit unfilled, `RETRACE` reaches it, and `RISE` carries a
#: market entry taken at 102.89 out to a 1-ATR target.
AFTER = (102.9, 103.1, 102.6, 102.8)
RETRACE = (102.9, 103.0, 101.0, 102.5)
RISE = (102.9, 104.5, 102.8, 104.4)


def _fine_bars(candle: tuple[float, float, float, float], when: int) -> list[Bar]:
    """`PER_CANDLE` five-minute bars whose roll-up is exactly `candle`.

    The path walks open to low to high to close, so the low is reached first.
    A fill test that needs the other order builds its own path.
    """
    o, h, low, c = candle
    legs = [o, low, h, c]
    out: list[Bar] = []
    span = PER_CANDLE // (len(legs) - 1)
    prices = [
        legs[k] + (legs[k + 1] - legs[k]) * j / span
        for k in range(len(legs) - 1)
        for j in range(span)
    ]
    prices.append(c)
    previous = o
    for k, price in enumerate(prices[:PER_CANDLE]):
        nxt = prices[k + 1]
        out.append(
            Bar(
                bar_type=FINE,
                open=Price(previous, 5),
                high=Price(max(previous, price, nxt), 5),
                low=Price(min(previous, price, nxt), 5),
                close=Price(nxt, 5),
                volume=Quantity(1_000_000, 0),
                ts_event=when + k * STEP_NS,
                ts_init=when + k * STEP_NS,
            )
        )
        previous = nxt
    return out


def _stream(candles: list[tuple[float, float, float, float]]) -> list[Bar]:
    out: list[Bar] = []
    for k, candle in enumerate(candles):
        out.extend(_fine_bars(candle, START_NS + k * PER_CANDLE * STEP_NS))
    return out


def _config(**levers) -> ImpulsePullbackConfig:
    base = {
        "instrument_id": INSTRUMENT.id,
        "bar_type": FINE,
        "trade_size": Decimal("10000"),
        "risk": 0.0,
        "valid_candles": 3,
        "hold_candles": 3,
    }
    base.update(levers)
    return ImpulsePullbackConfig(**base)


def _engine() -> BacktestEngine:
    """A hedging venue on bar execution, which is what the fill rule is about."""
    engine = BacktestEngine(
        config=BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(log_level="ERROR"))
    )
    engine.add_venue(
        venue=VENUE,
        oms_type=OmsType.HEDGING,
        account_type=AccountType.MARGIN,
        base_currency=USD,
        starting_balances=[Money(1_000_000, USD)],
        bar_execution=True,
        default_leverage=Decimal(30),
    )
    engine.add_instrument(INSTRUMENT)
    return engine


def _run(candles, **levers) -> tuple[ImpulsePullback, BacktestEngine]:
    """One engine over `candles`, returning the strategy and the engine.

    `dispose_on_completion` is never reached here, which matters: disposing
    zeroes the order counts while keeping the P&L, so a caller reading counts
    off a disposed engine concludes nothing traded.
    """
    engine = _engine()
    engine.add_data(_stream(candles))
    strategy = ImpulsePullback(config=_config(**levers))
    engine.add_strategy(strategy)
    engine.run()
    return strategy, engine


def _gross(engine: BacktestEngine) -> float:
    """Realised P&L before cost, which is what a mirror check must sum.

    Commission is charged to **both** sides, so including it puts twice one
    round trip into `real + mirror` and reads as a side the accounting carries.
    """
    return sum(
        p.realized_pnl.as_double() + sum(c.as_double() for c in p.commissions())
        for p in engine.cache.positions()
    )


def _warm() -> list[tuple[float, float, float, float]]:
    """Fifteen quiet candles, which is enough for a Wilder ATR of 1.0."""
    return [QUIET] * 15


# ------------------------------------------------------------------ the detector


def _candles(*rows: tuple[float, float, float, float]) -> list[Candle]:
    return [Candle(k, *row) for k, row in enumerate(rows)]


def test_an_impulse_that_leaves_a_gap_the_same_way_is_the_signal() -> None:
    """Range, close position and imbalance all hold, so the side is the close's."""
    rows = _candles(QUIET, QUIET, IMPULSE)
    assert impulse_side(rows, 1.0, range_mult=1.0, close_pos=2.0 / 3.0) == 1


def test_the_mirror_shape_reads_short() -> None:
    down = (99.0, 99.4, 97.0, 97.1)
    rows = _candles(QUIET, QUIET, down)
    assert impulse_side(rows, 1.0, range_mult=1.0, close_pos=2.0 / 3.0) == -1


def test_an_impulse_that_leaves_no_gap_is_not_the_signal() -> None:
    """**The imbalance is the condition, not decoration.** Without it the same
    shape fires, and the study's no-imbalance arm read +0.008 on gold."""
    overlapping = (100.0, 103.0, 100.4, 102.9)
    rows = _candles(QUIET, QUIET, overlapping)
    assert impulse_side(rows, 1.0, range_mult=1.0, close_pos=2.0 / 3.0) == 0


def test_a_close_outside_the_outer_third_is_not_the_signal() -> None:
    middling = (101.0, 103.0, 100.6, 101.8)
    rows = _candles(QUIET, QUIET, middling)
    assert impulse_side(rows, 1.0, range_mult=1.0, close_pos=2.0 / 3.0) == 0


def test_a_range_under_the_multiple_is_not_the_signal() -> None:
    small = (101.0, 101.4, 100.6, 101.35)
    rows = _candles(QUIET, QUIET, small)
    assert impulse_side(rows, 1.0, range_mult=1.0, close_pos=2.0 / 3.0) == 0


def test_the_imbalance_is_measured_against_two_candles_back_and_not_a_gap_helper() -> None:
    """**A gap a later candle fills is still a live signal.**

    `indicators.levels.gaps` emits unfilled gaps only, which is knowledge from
    after the decision and was once worth +0.50 R on the filter alone. This
    detector sees only candles up to `i`, so a filled gap still fires.
    """
    later = _candles(QUIET, QUIET, IMPULSE, (102.9, 103.0, 99.0, 99.5))
    assert impulse_side(later[:3], 1.0, range_mult=1.0, close_pos=2.0 / 3.0) == 1
    assert impulse_side(later, 1.0, range_mult=1.0, close_pos=2.0 / 3.0) == 0


def test_two_candles_are_not_enough_to_read_an_imbalance() -> None:
    assert impulse_side(_candles(QUIET, IMPULSE), 1.0, range_mult=1.0, close_pos=2.0 / 3.0) == 0


def test_a_dead_volatility_unit_refuses_rather_than_dividing_by_it() -> None:
    rows = _candles(QUIET, QUIET, IMPULSE)
    assert impulse_side(rows, 0.0, range_mult=1.0, close_pos=2.0 / 3.0) == 0


def _plunge(when: int, top: float, bottom: float) -> list[Bar]:
    """A candle whose **first** five-minute bar falls from `top` to `bottom`.

    `_fine_bars` walks gradually, so no single bar of it ever spans a limit
    and that limit's stop. This one does, which is the only way to reach the
    venue's rejection of a stop already through the market.
    """
    out = [
        Bar(
            bar_type=FINE,
            open=Price(top, 5),
            high=Price(top, 5),
            low=Price(bottom, 5),
            close=Price(bottom, 5),
            volume=Quantity(1_000_000, 0),
            ts_event=when,
            ts_init=when,
        )
    ]
    out.extend(
        Bar(
            bar_type=FINE,
            open=Price(bottom, 5),
            high=Price(bottom, 5),
            low=Price(bottom, 5),
            close=Price(bottom, 5),
            volume=Quantity(1_000_000, 0),
            ts_event=when + k * STEP_NS,
            ts_init=when + k * STEP_NS,
        )
        for k in range(1, PER_CANDLE)
    )
    return out


def test_a_refused_barrier_flattens_the_position_instead_of_running_it_bare() -> None:
    """**A rejected stop is the failure that reads as profit.**

    The venue rejects a stop already through the market and the contingency
    rejects its target with it, so the position would run to the time exit
    with nothing holding it - a target and no stop read +0.44 R once.
    """
    # `AFTER` holds price above the midpoint so the limit is placed and rests;
    # the plunge then takes it. A plunge in the candle straight after the
    # signal is refused by `_enter` instead, the market being through it.
    candles = [*_warm(), IMPULSE, AFTER]
    bars = _stream(candles)
    when = START_NS + len(candles) * PER_CANDLE * STEP_NS
    # The midpoint is 101.80 and the stop a full ATR below it, so one bar from
    # 102.50 to 99.00 fills the limit with the stop already breached.
    bars.extend(_plunge(when, 102.5, 99.0))
    bars.extend(_fine_bars(QUIET, when + PER_CANDLE * STEP_NS))

    engine = _engine()
    engine.add_data(bars)
    strategy = ImpulsePullback(config=_config(entry=MIDPOINT))
    engine.add_strategy(strategy)
    engine.run()

    assert strategy.counts["refused"] >= 1, "the plunge did not reach the rejection"
    assert strategy.counts["naked"] >= 1, "a position was left with no barrier"
    # `on_stop` flattens everything, so "it closed" is not the question. The
    # question is *when*: inside the plunge candle, or carried to the end.
    closed = engine.cache.positions_closed()
    assert len(closed) == 1
    assert closed[0].ts_closed < when + PER_CANDLE * STEP_NS, (
        "the bare position was carried past the plunge instead of flattened on it"
    )


def test_the_rule_imports_no_drawing_helper() -> None:
    """**`indicators.levels.gaps` emits unfilled gaps only.**

    It walks the bars after a gap and drops any a later candle traded back
    into, which is knowledge from after the decision and was once worth
    +0.50 R on the filter alone. The imbalance here is two comparisons.
    """
    tree = ast.parse(pathlib.Path(impulse_pullback.__file__).read_text())
    modules = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
    }
    assert modules, "an empty import set would pass this vacuously"
    # Nautilus's own `indicators` are fine; this desk's `levels` is the one
    # that walks past the decision, so only our own modules are judged.
    ours = [m for m in modules if m.startswith(("till_infinity", "."))]
    borrowed = [m for m in ours if "levels" in m or "drawing" in m or "indicators" in m]
    assert not borrowed, f"a drawing helper reaches into the future: {borrowed}"


# -------------------------------------------------------------------- the buckets


def test_fine_bars_roll_up_into_the_candle_they_belong_to() -> None:
    """The roll-up is the signal candle, so a wrong one is a wrong detector."""
    store = Buckets(14_400)
    closed = [store.push(bar) for bar in _fine_bars(IMPULSE, START_NS)]
    assert all(c is None for c in closed), "no candle closes until a later bucket arrives"
    done = store.push(_fine_bars(QUIET, START_NS + PER_CANDLE * STEP_NS)[0])
    assert done is not None
    assert (done.open, done.high, done.low, done.close) == IMPULSE


def test_a_bucket_with_no_bars_closes_the_one_before_it_rather_than_being_invented() -> None:
    """**A weekend is a hole, not a flat candle.** The detector compares `i-2`
    by position, which is what the study's contiguous-only arm measured."""
    store = Buckets(14_400)
    for bar in _fine_bars(QUIET, START_NS):
        store.push(bar)
    far = START_NS + 20 * PER_CANDLE * STEP_NS
    done = store.push(_fine_bars(IMPULSE, far)[0])
    assert done is not None, "the quiet candle closed"
    assert store.push(_fine_bars(QUIET, far + PER_CANDLE * STEP_NS)[0]).bucket == far // (
        14_400 * 1_000_000_000
    )


# ------------------------------------------------------------------ the fill clock


class Clocking:
    """`_clock_declines` alone, with the clock handed in.

    The real method borrowed onto a plain object: `Actor.config` is not
    writable, so a subclass of the rule cannot be given a fake config.
    """

    _clock_declines = ImpulsePullback._clock_declines

    def __init__(self, spec: str, bucket: int = 14_400) -> None:
        self.config = SimpleNamespace(
            bar_type=BarType.from_str(f"{INSTRUMENT.id}-{spec}-LAST-EXTERNAL"),
            signal_seconds=bucket,
        )


@pytest.mark.parametrize("spec", ["4-HOUR", "1-HOUR", "30-MINUTE"])
def test_a_clock_too_coarse_to_resolve_a_fill_is_refused(spec: str) -> None:
    """**The whole point of the rule's wiring.**

    An H4 bar cannot order a limit touch against its own extreme: the two
    defensible conventions differ by 0.17 R a trade against a 0.14 R claim,
    and a driftless walk paid +0.103 R under the optimistic one.
    """
    assert "fill clock" in Clocking(spec)._clock_declines()


@pytest.mark.parametrize("spec", ["5-MINUTE", "15-MINUTE", "1-MINUTE"])
def test_a_clock_fine_enough_to_resolve_a_fill_is_accepted(spec: str) -> None:
    assert Clocking(spec)._clock_declines() == ""


def test_a_clock_that_does_not_divide_the_signal_candle_is_refused() -> None:
    """A fine bar straddling a bucket boundary is filed whole in one of them,
    so the roll-up would not be the candle the rule names."""
    assert "fill clock" in Clocking("5-MINUTE", bucket=14_000)._clock_declines()


def test_a_desk_on_the_signal_clock_stops_rather_than_trading_its_own_bar() -> None:
    """The refusal reaches the engine, so a misconfigured desk is visibly dead."""
    strategy, _ = _run(
        _warm() + [IMPULSE] + [QUIET] * 4,
        bar_type=BarType.from_str(f"{INSTRUMENT.id}-4-HOUR-LAST-EXTERNAL"),
    )
    assert strategy.counts["entered"] == 0


# ---------------------------------------------------------------------- the arms


def test_the_market_arm_brackets_its_entry_with_both_barriers() -> None:
    """**Arm A, the one the study found carries the return.**

    Every exit has to be accepted. Hand-submitted reduce-only legs were
    refused on 217 of 302 positions in an earlier study, leaving most trades a
    target and no stop, which read a spurious +0.44 R.
    """
    strategy, engine = _run(_warm() + [IMPULSE] + [AFTER] * 4, entry=MARKET)
    assert strategy.counts["signals"] == 1
    assert strategy.counts["entered"] == 1
    orders = engine.cache.orders()
    kinds = {o.order_type for o in orders}
    assert OrderType.MARKET in kinds, f"no entry among {kinds}"
    assert OrderType.STOP_MARKET in kinds, f"no stop among {kinds}"
    assert sum(1 for o in orders if o.order_type == OrderType.LIMIT) == 1, "one target"
    refused = [o for o in orders if o.status.name in ("DENIED", "REJECTED")]
    assert not refused, f"a leg the venue would not take: {refused}"


def test_the_midpoint_arm_rests_a_limit_at_the_signal_candles_midpoint() -> None:
    """**Arm B, the rule as published.** The level is `(high + low) / 2`."""
    strategy, engine = _run(_warm() + [IMPULSE] + [AFTER] * 4, entry=MIDPOINT)
    assert strategy.counts["entered"] == 1
    entry = next(o for o in engine.cache.orders() if o.order_type == OrderType.LIMIT)
    assert float(entry.price) == pytest.approx(0.5 * (IMPULSE[1] + IMPULSE[2]), abs=1e-4)
    assert entry.side == OrderSide.BUY, "the limit is taken with the impulse"


def test_the_resting_limit_cannot_fill_on_the_signal_candles_own_bars() -> None:
    """**The leak this rule's wiring exists to close.**

    The midpoint sits inside the signal candle's own range, so a rule deciding
    on that candle fills there. Here the limit is submitted after the candle
    closed, and the fill stamp proves it: no fill may precede the next bucket.
    """
    _, engine = _run(_warm() + [IMPULSE, RETRACE] + [AFTER] * 3, entry=MIDPOINT)
    entry = next(o for o in engine.cache.orders() if o.order_type == OrderType.LIMIT)
    assert entry.is_closed, "the retrace to 101.0 reached the 101.80 midpoint"
    boundary = START_NS + 16 * PER_CANDLE * STEP_NS
    assert entry.ts_last > boundary, "filled inside the signal candle"


def test_a_limit_nobody_came_back_to_is_cancelled_when_its_validity_runs_out() -> None:
    """**A resting order with no deadline trades on stale information.**

    Counted in candles, not seconds: a seconds deadline falling inside a
    weekend expires on the gap, which put three FX exits on a Sunday reopen.
    """
    strategy, engine = _run(_warm() + [IMPULSE] + [AFTER] * 6, entry=MIDPOINT, valid_candles=2)
    assert strategy.counts["expired"] == 1
    assert strategy.counts["timed_out"] == 0, "nothing filled, so nothing timed out"
    assert not engine.cache.positions()


def test_a_fill_that_reaches_neither_barrier_is_closed_on_the_clock() -> None:
    """**The time exit, and its barriers go with it.**

    The legs are cancelled before the close: a reduce-only leg left working
    against a flat book is refused, and a refused cancel leaves a naked order
    that can re-open the position the clock just shut.
    """
    strategy, engine = _run(
        _warm() + [IMPULSE] + [AFTER] * 8, entry=MARKET, hold_candles=3, stop_mult=4.0
    )
    assert strategy.counts["timed_out"] == 1
    assert all(p.is_closed for p in engine.cache.positions())
    assert not [o for o in engine.cache.orders() if o.status.name == "REJECTED"]


def test_the_mirror_takes_the_other_side_of_the_same_fill() -> None:
    """**The accounting check.** Real plus mirror must come to zero.

    A non-zero sum is the tie rule and the overshoot, not the market: it says
    the measurement carries a side of its own, which is how a driftless walk
    was once paid +0.103 R a trade.
    """
    path = _warm() + [IMPULSE, RISE] + [AFTER] * 3
    real, real_engine = _run(path, entry=MARKET)
    mirror, mirror_engine = _run(path, entry=MARKET, mirror=True)
    assert real.counts["signals"] == mirror.counts["signals"] >= 1
    long = next(o for o in real_engine.cache.orders() if o.order_type == OrderType.MARKET)
    short = next(o for o in mirror_engine.cache.orders() if o.order_type == OrderType.MARKET)
    assert long.side == OrderSide.BUY
    assert short.side == OrderSide.SELL
    assert float(long.avg_px) == pytest.approx(float(short.avg_px), abs=1e-6)
    won = _gross(real_engine)
    lost = _gross(mirror_engine)
    assert won > 0.0, "the target was reached, so the real arm is the winner"
    assert won + lost == pytest.approx(0.0, abs=1e-6), f"a side of its own: {won} + {lost}"


def test_a_serial_rule_takes_one_position_at_a_time() -> None:
    """The de-overlapped arm. The measured headline overlaps, so this is a lever."""
    path = _warm() + [IMPULSE, IMPULSE] + [AFTER] * 4
    levers = {"entry": MARKET, "hold_candles": 30, "stop_mult": 4.0}
    overlapping, _ = _run(path, serial=False, **levers)
    serial, _ = _run(path, serial=True, **levers)
    assert overlapping.counts["signals"] == serial.counts["signals"]
    assert serial.counts["entered"] < overlapping.counts["entered"]


def test_one_bad_bar_does_not_stop_the_engine() -> None:
    """**`Actor.handle_bar` logs and then re-raises**, so an unguarded handler
    takes the node down - measured at one bar of five."""
    strategy, _ = _run(_warm() + [IMPULSE] + [AFTER] * 2)
    broken = ImpulsePullback(config=_config())
    broken.buckets = None
    broken.on_bar(_fine_bars(QUIET, START_NS)[0])
    assert strategy.counts["entered"] == 1, "the healthy run still traded"


# --- one position per correlated group -------------------------------------


def _rule(symbol: str, **levers) -> ImpulsePullback:
    """A strategy whose instrument is `symbol`, built but never started."""
    cfg = _config(instrument_id=InstrumentId(Symbol(symbol), VENUE), **levers)
    return ImpulsePullback(config=cfg)


def test_the_group_map_is_earned_by_measurement() -> None:
    # **Only what has been measured is grouped.** Platinum and copper are
    # mapped instruments here, so their absence from GROUPS is a decision and
    # not an oversight - a guessed group refuses trades for an untrue reason.
    assert exposure.group_of("XAUUSD") == "metals"
    assert exposure.group_of("XAGUSD") == "metals"
    assert exposure.group_of("XPTUSD") == ""
    assert exposure.group_of("XCUUSD") == ""
    assert exposure.group_of("EURUSD") == ""
    assert exposure.legs("xptusd") != ("", ""), "platinum is mapped, so this is a choice"


def test_either_spelling_of_a_feed_groups() -> None:
    # MT5 names carry no separator, Nautilus FX helpers do, and the same
    # instrument must not group under one spelling and not the other.
    assert exposure.group_of("XAG/USD") == "metals"
    assert exposure.group_of("xagusd") == "metals"
    assert exposure.group_held("XAG/USD", ["XAUUSD"]) == "XAUUSD"
    assert exposure.group_of("EUR/USD") == ""


def test_a_correlated_instrument_is_found_and_its_own_feed_is_not() -> None:
    assert exposure.group_held("XAGUSD", ["XAUUSD"]) == "XAUUSD"
    assert exposure.group_held("XAUUSD", ["XAGUSD"]) == "XAGUSD"
    # The same feed twice is a different question, answered by a different rule.
    assert exposure.group_held("XAGUSD", ["XAGUSD"]) == ""
    assert exposure.group_held("XAGUSD", ["EURUSD", "GBPUSD"]) == ""
    assert exposure.group_held("EURUSD", ["GBPUSD"]) == ""


def test_the_rule_sees_a_metal_another_rule_opened() -> None:
    # The feeds come from the whole book, so a position this rule did not open
    # still counts - that is the case the guard exists for.
    assert _rule("XAGUSD")._group_held(["XAUUSD"]) == "XAUUSD"
    assert _rule("XAGUSD")._group_held(["EURUSD"]) == ""
    assert _rule("XAGUSD")._group_held([]) == ""
    assert _rule("EURUSD")._group_held(["XAUUSD"]) == ""


def test_the_cache_is_only_read_when_the_switch_is_on() -> None:
    # **The switch must gate the read, not just the refusal.** Reading every
    # open position on every signal is work a desk that never groups should
    # not pay for, and a guard that collects then discards reads as wired.
    text = pathlib.Path(impulse_pullback.__file__).read_text()
    body = text[text.index("open_feeds = (") : text.index("if held := self._group_held")]
    assert "if self.config.one_per_group" in body
    assert "else []" in body


def test_the_switch_is_off_by_default_and_the_count_is_reportable() -> None:
    # **The passing control.** A gate that is never consulted and a gate that
    # always refuses read the same way in a journal, so pin both ends: the
    # default must not change what any shipped desk holds, and the refusal
    # must have somewhere to be counted.
    assert _config().one_per_group is False
    assert _config(one_per_group=True).one_per_group is True
    assert "grouped" in COUNTS
    assert _rule("XAGUSD").counts["grouped"] == 0
