"""ZMA: band stretch and summed log returns, combined across timeframes by attention.

Each gate below has a control that passes it, so a dead gate cannot read as a
strict one. The engine tests run on gold-priced 15-minute bars with a 1-hour
frame aggregated from them, which is the shape a desk runs.
"""

from __future__ import annotations

import itertools
import math
import random
from decimal import Decimal

import pytest

from till_infinity.strategies.zma import (
    Frame,
    Reading,
    Zma,
    ZmaConfig,
    blend,
    combined,
    concentration,
    confirmed,
    damping,
    leaning,
    net,
    net_bounds,
    price_at,
    regime_p,
    signal,
    spearman,
    weights,
)

THRESHOLD = 2.0


def _config(**kw) -> ZmaConfig:
    from nautilus_trader.model.data import BarType

    base = {
        "instrument_id": "XAU/USD.SIM",
        "bar_type": BarType.from_str("XAU/USD.SIM-15-MINUTE-MID-EXTERNAL"),
        "threshold": THRESHOLD,
    }
    return ZmaConfig(**(base | kw))


def _stretched_down(cumsum: float) -> Reading:
    """A bar whose low reached three sigmas under the band, with momentum `cumsum`."""
    return Reading(z_close=-1.5, z_high=-0.5, z_low=-3.0, cumsum=cumsum)


# ----------------------------------------------------------------- attention


def test_attention_sums_to_one_and_moves_toward_the_frame_that_improves() -> None:
    """The weights are a softmax over track records. Equal scores are the
    control: they must give equal weights, or the improvement below could be a
    bias toward a position in the list."""
    flat = weights([0.0, 0.0, 0.0, 0.0], 0.25)
    assert flat == pytest.approx([0.25] * 4)
    before = weights([0.0, 0.1, 0.0, 0.0], 0.25)
    after = weights([0.0, 0.3, 0.0, 0.0], 0.25)
    for got in (before, after):
        assert sum(got) == pytest.approx(1.0)
    assert after[1] > before[1] > 0.25
    assert all(a < b for a, b in zip(after[::2], before[::2], strict=True))


def test_a_lone_spike_in_score_cannot_zero_the_other_frames() -> None:
    """`CAP` floors every weight at exp(-6) of the best. Without it one frame
    scoring 1.0 at a temperature of 0.01 is a lookup, not attention."""
    got = weights([1.0, -1.0], 0.01)
    assert got[1] / got[0] == pytest.approx(math.exp(-6.0))


def test_the_score_is_a_rank_correlation_with_the_next_move() -> None:
    xs = [0.1, 0.5, 0.2, 0.9, 0.4]
    assert spearman(xs, [2 * x for x in xs]) == pytest.approx(1.0)
    assert spearman(xs, [-x for x in xs]) == pytest.approx(-1.0)
    assert spearman(xs, [3.0] * 5) == 0.0, "a flat outcome has no rank to agree with"


def test_combining_applies_z_weights_to_z_and_slope_weights_to_momentum() -> None:
    """With separate weights a frame can lead the stretch and not the momentum.
    One-hot weights make the routing visible field by field."""
    a = Reading(1.0, 2.0, 0.5, 0.1)
    b = Reading(-1.0, 0.0, -2.0, -0.2)
    got = combined([a, b], [1.0, 0.0], [0.0, 1.0])
    assert (got.z_close, got.z_high, got.z_low) == (1.0, 2.0, 0.5)
    assert got.cumsum == -0.2


# --------------------------------------------------------------- the momentum


def test_the_cumsum_term_flips_a_fade_against_a_flat_control() -> None:
    """The same three-sigma stretch: returns turning back lift it over the
    threshold, returns still running away hold it under, and a flat sum sits
    between. The term is a distance on the stretch, never a veto, so even
    running away leaves a positive strength."""
    cfg = _config(momentum="cumsum")
    turning, flat, running = (net(_stretched_down(s), cfg) for s in (0.2, 0.0, -0.2))
    assert signal(turning, THRESHOLD) == 1
    assert signal(running, THRESHOLD) == 0
    assert running < flat < turning
    assert flat == pytest.approx(3.0), "a flat sum should leave the stretch as it is"
    assert running > 0.0
    off = _config(momentum="off")
    assert {net(_stretched_down(s), off) for s in (0.2, 0.0, -0.2)} == {flat}


def test_momentum_is_off_by_default_so_the_stretch_alone_decides() -> None:
    """The slope arms read flat to negative in the first backtest, so the default
    trades the stretch alone. Without this, a default flipped to `cumsum` would
    quietly put a momentum term into every desk that names zma."""
    assert _config().momentum == "off"
    readings = [net(_stretched_down(s), _config()) for s in (0.2, 0.0, -0.2)]
    assert readings == pytest.approx([3.0, 3.0, 3.0]), "momentum moved the default reading"
    with_term = {net(_stretched_down(s), _config(momentum="cumsum")) for s in (0.2, -0.2)}
    assert len(with_term) == 2, "control: with the term on, the same bars read apart"


def test_follow_takes_the_other_side_of_the_same_reading() -> None:
    stretched_up_rising = _stretched_down(-0.2).mirrored()
    follow, fade = (_config(combine=c, momentum="cumsum") for c in ("follow", "fade"))
    assert signal(net(stretched_up_rising, follow), THRESHOLD) == 1
    assert signal(net(stretched_up_rising, fade), THRESHOLD) == 0


def test_the_short_side_is_the_long_side_on_the_mirrored_chart() -> None:
    """One code path for both sides. A sign slip in either half would break
    the antisymmetry on some draw; the wicks and the momentum are both in it."""
    rng = random.Random(2)
    for combine in ("fade", "follow"):
        for stretch in ("wicks", "close"):
            for momentum in ("off", "cumsum"):
                cfg = _config(combine=combine, stretch=stretch, momentum=momentum)
                for _ in range(200):
                    r = Reading(*(rng.gauss(0, 2) for _ in range(3)), rng.gauss(0, 0.2))
                    assert net(r.mirrored(), cfg) == pytest.approx(-net(r, cfg))


def test_the_wick_reads_a_stretch_the_close_hides() -> None:
    """A low that reached three sigmas and a close that came back: `wicks`
    sees it, `close` does not. The operator's reason for reading the high and low."""
    r = Reading(z_close=-0.2, z_high=-0.1, z_low=-3.0)
    assert net(r, _config(stretch="wicks")) == pytest.approx(3.0)
    assert net(r, _config(stretch="close")) == pytest.approx(0.2)


# ----------------------------------------------------------------- the engine


def _frame(n: int, shocks: bool):
    """15-minute gold bars, an alternating 0.3 wiggle, and (if `shocks`) a
    12-dollar excursion every 37 bars that unwinds over seven, alternating up
    and down. The wiggle alone has no stretch on any frame."""
    import numpy as np
    import pandas as pd

    close = 2000.0 + 0.3 * np.where(np.arange(n) % 2 == 0, 1.0, -1.0)
    if shocks:
        shape = np.array([0.4, 1.0, 0.8, 0.55, 0.3, 0.15, 0.05]) * 12.0
        for start in range(60, n - 10, 37):
            close[start : start + 7] += shape * (1 if (start // 37) % 2 else -1)
    opened = np.r_[close[0], close[:-1]]
    return pd.DataFrame(
        {
            "open": opened,
            "high": np.maximum(opened, close) + 0.2,
            "low": np.minimum(opened, close) - 0.2,
            "close": close,
            "volume": 1.0,
        },
        index=pd.date_range("2024-01-01 00:15", periods=n, freq="15min", tz="UTC"),
    )


class _Snapshot(Zma):
    """Records what the rule holds at the moment it goes live."""

    def _go_live(self, why: str) -> None:
        self.at_live = (_state(self), len(self.cache.orders()))
        super()._go_live(why)


def _state(strategy: Zma) -> dict:
    return {f.interval: (f.reading, list(f.record)) for f in strategy.frames.values()}


def _run(frame, history=None, catalog_dir=None, **kw):
    """One engine run; orders, counts and the decision trace, collected before dispose.

    `history` goes in a catalogue the warm pass reads and is never streamed.
    """
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.data import BarType
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.objects import Money
    from nautilus_trader.persistence.wranglers import BarDataWrangler
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    instrument = TestInstrumentProvider.default_fx_ccy("XAU/USD")
    engine.add_venue(
        venue=Venue("SIM"),
        oms_type=OmsType.HEDGING,
        account_type=AccountType.MARGIN,
        base_currency=None,
        starting_balances=[Money(10_000_000, instrument.quote_currency)],
    )
    engine.add_instrument(instrument)
    bar_type = BarType.from_str(f"{instrument.id}-15-MINUTE-MID-EXTERNAL")
    wrangler = BarDataWrangler(bar_type, instrument)
    engine.add_data(wrangler.process(frame))
    if history is not None:
        from nautilus_trader.persistence.catalog import ParquetDataCatalog

        book = ParquetDataCatalog(str(catalog_dir))
        book.write_data([instrument])
        book.write_data(wrangler.process(history))
        engine.kernel.data_engine.register_catalog(book)
    settings = {
        "instrument_id": instrument.id,
        "bar_type": bar_type,
        "timeframes": ("15m", "1h"),
        "z_bars": 50,
        "slope_bars": 10,
        "risk": 0.0,
        "trade_size": Decimal(1000),
    }
    strategy = _Snapshot(ZmaConfig(**(settings | kw)))
    engine.add_strategy(strategy)
    engine.run()
    orders = list(engine.cache.orders())
    counts = dict(strategy.counts)
    trace = list(strategy.trace)
    _run.last = strategy.at_live, _state(strategy), dict(strategy.warmed)
    engine.dispose()
    return orders, counts, trace


def _entries(orders):
    return [o for o in orders if not o.is_reduce_only and o.is_closed and o.filled_qty > 0]


def test_the_rule_fires_both_ways_on_excursions_and_stays_quiet_without_them() -> None:
    """The constructed series must reach the threshold before the control's
    silence means anything: a rule that never fires and one that correctly
    declines produce the same transcript. Both frames must be in the weights,
    or the 1-hour composite never arrived."""
    orders, counts, trace = _run(_frame(800, shocks=True))
    assert max(abs(t[1]) for t in trace) >= THRESHOLD
    assert any(len(t[2]) == 2 for t in trace), "the 1-hour frame never entered the weights"
    sides = {str(o.side) for o in _entries(orders)}
    assert counts["entries"] >= 6, counts
    assert len(sides) == 2, f"only {sides} entries: one side is dead"

    _, quiet, still = _run(_frame(800, shocks=False))
    assert quiet["decisions"] > 700, "the control never reached a decision"
    assert any(len(t[2]) == 2 for t in still)
    assert quiet["signals"] == 0, quiet
    assert max(abs(t[1]) for t in still) < THRESHOLD / 4


def test_a_decision_is_unchanged_when_later_bars_are_appended() -> None:
    """No look-ahead: the trace up to bar t is a function of bars up to t."""
    full = _frame(600, shocks=True)
    _, _, short = _run(full.iloc[:400])
    _, _, long = _run(full)
    assert len(short) > 300
    assert long[: len(short)] == short


def _hourly_only_net_at(frame, ts) -> float:
    _, _, trace = _run(frame, timeframes=("1h",))
    return {t[0]: t[1] for t in trace}[ts]


def test_the_forming_bar_is_never_read_and_a_closed_bar_is() -> None:
    """On a 1-hour frame read from a 15-minute clock, a decision at hh:30 sits
    inside a forming hour. Moving that hour's 15-minute highs and lows must not
    move it; moving the high that closed the previous hour must, which is the
    control that the decision reads highs at all."""
    frame = _frame(600, shocks=True)
    at = 401  # 00:15 + 401 * 15 minutes is hh:30
    stamp = frame.index[at]
    assert stamp.minute == 30
    ts = int(stamp.value)
    base = _hourly_only_net_at(frame, ts)

    forming = frame.copy()
    for i in (at - 1, at):
        forming.iloc[i, forming.columns.get_loc("high")] += 9.0
        forming.iloc[i, forming.columns.get_loc("low")] -= 9.0
    assert _hourly_only_net_at(forming, ts) == base

    closed = frame.copy()
    closed.iloc[at - 2, closed.columns.get_loc("high")] += 9.0
    assert frame.index[at - 2].minute == 0
    assert _hourly_only_net_at(closed, ts) != base


def test_the_entry_fills_at_the_close_of_the_bar_that_decided_it() -> None:
    """A bar-fed engine fills a market order at the deciding bar's close, not
    the next open (AGENTS.md). The rule names that close in its `price` tag;
    with no quotes the per-side cost is zero, so the signed gap must be too."""
    orders, _, _ = _run(_frame(800, shocks=True))
    entries = _entries(orders)
    assert entries
    for order in entries:
        named = float(next(t for t in order.tags if t.startswith("price=")).split("=")[1])
        assert float(order.avg_px) == pytest.approx(named, abs=1e-5), order.tags


# ------------------------------------------------------------- the warm pass

#: Five days of score keep the warm request near 770 bars of 15m history.
WARM = {"score_days": 5.0, "min_scored": 20}


def _split(n_history: int = 1_000, n_live: int = 120):
    full = _frame(n_history + n_live, shocks=True)
    return full.iloc[:n_history], full.iloc[n_history:]


def test_the_first_live_decision_is_already_weighted_by_attention(tmp_path) -> None:
    """With the warm pass, the frames' records fill from history and the first
    live bar decides on unequal weights. The control runs the same live bars
    with the pass off, and its first decision must be the cold 1/n."""
    history, live = _split()
    _, _, warm = _run(live, history=history, catalog_dir=tmp_path, **WARM)
    assert len(set(warm[0][2].values())) == 2, warm[0]
    _, _, cold = _run(live, warm=False, **WARM)
    assert set(cold[0][2].values()) == {1.0 / len(cold[0][2])}, cold[0]


def test_the_warm_pass_folds_history_and_submits_nothing(tmp_path) -> None:
    """The same history streamed live enters both ways; folded as history it
    must leave no order. Without the control, zero orders could be a series
    that never reaches the threshold."""
    history, live = _split()
    _, _, _ = _run(live, history=history, catalog_dir=tmp_path, **WARM)
    (_, orders_at_live), _, warmed = _run.last
    assert orders_at_live == 0
    assert warmed["15m"] > 700, warmed
    assert warmed["1h"] > 170, warmed
    streamed, _, _ = _run(history, warm=False, **WARM)
    assert _entries(streamed), "the history never fired, so the zero above proves nothing"


def test_warm_state_equals_the_state_reached_by_streaming_the_same_bars(tmp_path) -> None:
    """The warm pass folds history through the live `_fold`, so every frame's
    reading and scored record at the moment it goes live must equal a run that
    streamed those bars. A second fold path would drift here first."""
    history, live = _split()
    _run(live, history=history, catalog_dir=tmp_path, **WARM)
    (warm, _), _, _ = _run.last
    _run(history, warm=False, **WARM)
    _, streamed, _ = _run.last
    for interval in ("15m", "1h"):
        assert warm[interval][0] == streamed[interval][0], interval
        assert warm[interval][1] == streamed[interval][1], interval
        assert len(warm[interval][1]) >= WARM["min_scored"]


def test_every_frame_is_scored_over_the_same_calendar_span() -> None:
    """`score_days` is calendar time, so the 15m record holds four rows for
    each 1h row and both reach back the same span. The control is a longer
    span keeping more of both, which a count cap would not."""
    day = 86_400 * 10**9
    _run(_frame(1_200, shocks=True), warm=False, score_days=3.0)
    _, short, _ = _run.last
    for _, rows in short.values():
        assert rows[-1][4] - rows[0][4] < 3 * day
    assert len(short["15m"][1]) == pytest.approx(4 * len(short["1h"][1]), abs=4)
    _run(_frame(1_200, shocks=True), warm=False, score_days=6.0)
    _, long, _ = _run.last
    assert all(len(long[k][1]) > len(short[k][1]) for k in short)


def test_the_numpy_score_matches_scipy_with_ties() -> None:
    stats = pytest.importorskip("scipy.stats")
    rng = random.Random(5)
    for n in (3, 20, 500):
        xs = [rng.choice([-1.0, 0.0, 0.5, 2.0]) + rng.random() * (n > 20) for _ in range(n)]
        ys = [rng.choice([0.0, 1.0, 1.0, 3.0]) for _ in range(n)]
        assert spearman(xs, ys) == pytest.approx(stats.spearmanr(xs, ys).statistic, abs=1e-12)


# ------------------------------------------------------------------ the config


@pytest.mark.parametrize("bars", [50, 200])
def test_the_band_period_accepts_its_bounds(bars: int) -> None:
    assert _config(z_bars=bars).z_bars == bars


@pytest.mark.parametrize("bars", [49, 201])
def test_a_band_period_outside_50_to_200_refuses_at_construction(bars: int) -> None:
    with pytest.raises(ValueError, match="z_bars"):
        _config(z_bars=bars)


def test_no_timeframe_above_4h_is_accepted() -> None:
    """The default `15m, 1h, 4h` is the control that the check admits anything."""
    assert _config().timeframes == ("15m", "1h", "4h")
    with pytest.raises(ValueError, match="1d"):
        _config(timeframes=("15m", "1d"))


# ------------------------------------------------------- entry, exit and size

#: Ten minimum lots, so a scaled size or a half close stays above the floor of 1,000.
LOTS = {"trade_size": Decimal(10_000)}
OPTIONS = [
    {"entry": "band_limit"},
    {"entry": "confirm"},
    {"stop": "structural"},
    {"target": "mid"},
    {"target": "half_mid_trail"},
    {"time_stop_bars": 4},
    {"sizing": "strength"},
    {"sizing": "concentration"},
]


def _dips(n: int = 800):
    """The shock series with a second dip ten bars after each excursion, so a
    limit resting at the band edge is reached. Volume is large because a
    bar-fed engine fills a limit only up to the bar's volume."""
    import numpy as np

    frame = _frame(n, shocks=False)
    shape = np.array([0.4, 1.0, 0.8, 0.55, 0.3, 0.15, 0.05, 0, 0, 0, 0.5, 1.0, 0.6, 0.2]) * 12.0
    close = frame["close"].to_numpy().copy()
    for start in range(60, n - 15, 37):
        close[start : start + len(shape)] += shape * (1 if (start // 37) % 2 else -1)
    opened = np.r_[close[0], close[:-1]]
    frame["open"], frame["close"] = opened, close
    frame["high"] = np.maximum(opened, close) + 0.2
    frame["low"] = np.minimum(opened, close) - 0.2
    frame["volume"] = 1e9
    return frame


def _kinds(orders) -> dict[str, int]:
    out: dict[str, int] = {}
    for o in orders:
        key = f"{o.order_type.name}{'/ro' if o.is_reduce_only else ''}:{o.status.name}"
        out[key] = out.get(key, 0) + 1
    return out


def _tag(order, name: str) -> float:
    return float(next(t for t in order.tags if t.startswith(f"{name}=")).split("=", 1)[1])


@pytest.mark.parametrize("option", OPTIONS, ids=lambda o: "-".join(map(str, o.values())))
def test_an_option_leaves_every_decision_as_the_default_made_it(option) -> None:
    """The options act after the net reading: the decision stream must be the
    default's bar for bar, so any difference in trades is the option's own."""
    frame = _frame(800, shocks=True)
    _, _, base = _run(frame, **LOTS)
    _, _, got = _run(frame, **LOTS, **option)
    assert [(t[0], t[1]) for t in got] == [(t[0], t[1]) for t in base]


def test_price_at_solves_the_weighted_band_z_and_drops_flat_frames() -> None:
    x = price_at(-2.0, [100.0, 110.0], [2.0, 5.0], [0.5, 0.5])
    assert 0.5 * (x - 100.0) / 2.0 + 0.5 * (x - 110.0) / 5.0 == pytest.approx(-2.0)
    assert price_at(1.0, [100.0, 500.0], [2.0, 0.0], [0.5, 0.5]) == pytest.approx(104.0)
    assert price_at(1.0, [100.0], [0.0], [1.0]) is None


def test_band_limit_rests_at_the_edge_and_its_stop_follows_the_fill() -> None:
    """Resting limits that fill must end up protected: the stop sent with a
    resting entry is refused for want of a position, and the rule re-attaches
    it. The control is the default, which sends no limit at all."""
    # With momentum off the cross lands on the edge, so band_limit would be a market order.
    orders, _, _ = _run(_dips(), **LOTS, entry="band_limit", entry_bars=16, momentum="cumsum")
    kinds = _kinds(orders)
    assert kinds.get("LIMIT:FILLED", 0) >= 4, kinds
    live_stops = sum(
        v for k, v in kinds.items() if k.startswith("STOP_MARKET/ro") and "REJECTED" not in k
    )
    assert live_stops >= kinds["LIMIT:FILLED"], kinds
    base, _, _ = _run(_dips(), **LOTS, momentum="cumsum")
    assert not any(k.startswith("LIMIT") for k in _kinds(base))


def test_confirm_waits_for_the_stretch_to_ease_and_the_momentum_to_turn() -> None:
    """A long fade is confirmed when the low's z rises off its last bar and the
    summed returns point up; a still-extending low or a falling sum is the
    control, and the short side is the same test on the mirror."""
    cfg = _config(entry="confirm", momentum="cumsum")
    prev = Reading(-1.5, -0.5, -3.0, 0.0)
    easing_up = Reading(-1.2, -0.3, -2.5, 0.1)
    assert confirmed(1, easing_up, prev, cfg)
    assert not confirmed(1, Reading(-1.6, -0.6, -3.2, 0.1), prev, cfg)
    assert not confirmed(1, Reading(-1.2, -0.3, -2.5, -0.1), prev, cfg)
    assert confirmed(-1, easing_up.mirrored(), prev.mirrored(), cfg)


def test_confirm_enters_after_the_signal_bar_and_market_enters_on_it() -> None:
    frame = _frame(800, shocks=True)
    market, _, trace = _run(frame, **LOTS)
    confirm, counts, _ = _run(frame, **LOTS, entry="confirm")
    signal_bars = {
        t[0]
        for t, p in zip(trace[1:], trace, strict=False)
        if signal(t[1], THRESHOLD) != signal(p[1], THRESHOLD)
    }
    on_signal = {o.ts_init for o in _entries(market)}
    late = {o.ts_init for o in _entries(confirm)}
    assert on_signal <= signal_bars | {trace[0][0]}
    assert late, counts
    assert not late & on_signal, "confirm entered on a signal bar"


def test_structural_stop_sits_a_pad_beyond_the_signal_bar() -> None:
    """The stop is `stop_pad` signal-bar ranges past that bar's low (long) or
    high (short), and the tagged distance is measured to it. The default's
    distance is 3 ATR, which this geometry never equals."""
    import pandas as pd

    frame = _frame(800, shocks=True)
    orders, _, _ = _run(frame, **LOTS, stop="structural")
    entries = _entries(orders)
    assert entries
    for order in entries:
        bar = frame.loc[pd.Timestamp(order.ts_init, tz="UTC")]
        side = 1 if order.side.name == "BUY" else -1
        edge = bar["low"] if side > 0 else bar["high"]
        stop = edge - side * 0.1 * (bar["high"] - bar["low"])
        assert _tag(order, "stop_price") == pytest.approx(side * (_tag(order, "price") - stop))
    base, _, _ = _run(frame, **LOTS)
    assert {round(_tag(o, "stop_price"), 6) for o in _entries(base)}.isdisjoint(
        {round(_tag(o, "stop_price"), 6) for o in entries}
    )


def test_mid_target_rests_at_the_middle_and_never_exits_on_the_turn() -> None:
    frame = _frame(800, shocks=True)
    orders, counts, _ = _run(frame, **LOTS, target="mid")
    targets = [o for o in orders if o.order_type.name == "LIMIT" and o.is_reduce_only]
    assert len(targets) == counts["entries"] > 0
    assert counts["exits"] == 0
    for t, e in zip(targets, _entries(orders), strict=False):
        side = 1 if e.side.name == "BUY" else -1
        assert side * (float(t.price) - _tag(e, "price")) > 0.0, "a target behind the entry"
    base, base_counts, _ = _run(frame, **LOTS)
    assert base_counts["exits"] > 0
    assert not [o for o in base if o.order_type.name == "LIMIT"]


def _trailed(order) -> bool:
    """A stop whose trigger moved; the engine also updates quantities, which is no trail."""
    from nautilus_trader.model.events import OrderUpdated

    if order.order_type.name != "STOP_MARKET":
        return False
    first = str(order.init_event.options["trigger_price"])
    moves = [str(e.trigger_price) for e in order.events if isinstance(e, OrderUpdated)]
    return any(m not in ("None", first) for m in moves)


def test_half_mid_trail_closes_half_then_moves_the_stop() -> None:
    frame = _frame(800, shocks=True)
    orders, counts, _ = _run(frame, **LOTS, target="half_mid_trail")
    halves = [
        o
        for o in orders
        if o.order_type.name == "MARKET" and o.is_reduce_only and o.status.name == "FILLED"
    ]
    assert counts["halves"] > 0
    assert any(float(o.quantity) == 5_000 for o in halves)
    assert [o for o in orders if _trailed(o)], "the trail never moved a stop"
    base, base_counts, _ = _run(frame, **LOTS)
    assert base_counts["halves"] == 0
    assert not [o for o in base if _trailed(o)]


def _holds(orders) -> list[float]:
    """Seconds from each position's first fill to its last."""
    by_position: dict = {}
    for o in orders:
        if o.position_id is not None and o.status.name == "FILLED":
            by_position.setdefault(o.position_id, []).append(o.ts_last)
    return [(max(ts) - min(ts)) / 1e9 for ts in by_position.values() if len(ts) > 1]


def test_time_stop_bounds_the_hold_and_the_default_does_not() -> None:
    frame = _frame(800, shocks=True)
    bars = 4
    orders, counts, _ = _run(frame, **LOTS, time_stop_bars=bars)
    assert counts["time_stops"] > 0
    assert max(_holds(orders)) <= (bars + 1) * 900
    base, _, _ = _run(frame, **LOTS)
    assert max(_holds(base)) > (bars + 1) * 900


def test_strength_sizing_scales_with_the_net_and_caps_at_one() -> None:
    frame = _frame(800, shocks=True)
    orders, _, _ = _run(frame, **LOTS, sizing="strength")
    for order in _entries(orders):
        want = int(10_000 * min(1.0, 0.5 * abs(_tag(order, "net")) / THRESHOLD))
        assert float(order.quantity) == pytest.approx(want, abs=1)
    assert len({float(o.quantity) for o in _entries(orders)}) > 1
    base, _, _ = _run(frame, **LOTS)
    assert {float(o.quantity) for o in _entries(base)} == {10_000.0}


def test_concentration_sizing_reads_the_attention_weights() -> None:
    """At 1/n the weights carry no view and the size halves; a single frame
    gets the full size. The control is equal weights, which must size every
    entry at half."""
    assert concentration([0.5, 0.5]) == pytest.approx(0.0)
    assert concentration([1.0, 0.0]) == pytest.approx(1.0)
    frame = _frame(800, shocks=True)
    orders, _, _ = _run(frame, **LOTS, sizing="concentration")
    for order in _entries(orders):
        w = [float(t.split("=")[1]) for t in order.tags if t.startswith("w_")]
        assert float(order.quantity) == pytest.approx(
            10_000 * (0.5 + 0.5 * concentration(w)), abs=1
        )
    assert len({float(o.quantity) for o in _entries(orders)}) > 1
    flat, _, _ = _run(frame, **LOTS, sizing="concentration", attention="equal")
    assert {float(o.quantity) for o in _entries(flat)} == {5_000.0}


def test_option_values_are_checked_at_construction() -> None:
    """The defaults are the control that the checks admit anything."""
    assert _config().entry == "market"
    with pytest.raises(ValueError, match="entry"):
        _config(entry="pullback")
    with pytest.raises(ValueError, match="middle"):
        _config(target="mid", combine="follow")


# -------------------------------------------------------------- the registry


def test_the_rule_is_nameable_and_is_not_in_the_traded_book() -> None:
    from till_infinity.node import desks
    from till_infinity.strategies._leaves import BY_RULE

    assert BY_RULE["zma"].strategy is Zma
    assert BY_RULE["zma"].tag == "ZMA"
    assert "zma" not in desks.rules(), "zma was promoted into the default book"


def test_an_unknown_mode_refuses_at_construction() -> None:
    with pytest.raises(ValueError, match="combine"):
        Zma(_config(combine="revert"))


# ------------------------------------------------------- the dynamic threshold

DYNAMIC = {"threshold_mode": "attention_quantile"}
SIGNED = {"threshold_mode": "attention_signed_quantile"}

#: Entries of `_frame(800, shocks=True)` under `strength` sizing and `band_limit`,
#: recorded from the rule before `threshold_mode` existed: (bar, side, qty, price).
BEFORE = [
    (60, -1, 10000, 2005.1), (97, 1, 6334, 1994.9), (134, -1, 6334, 2005.1),
    (171, 1, 6334, 1994.9), (209, -1, 5951, 2011.7), (246, 1, 5892, 1988.3),
    (284, -1, 10000, 2009.9), (320, 1, 7471, 1988.3), (360, -1, 9006, 2005.54),
    (396, 1, 9965, 1993.7), (432, -1, 10000, 2009.9), (468, 1, 7346, 1988.3),
    (508, -1, 9146, 2005.51), (544, 1, 10000, 1993.7), (580, -1, 10000, 2009.9),
    (616, 1, 7334, 1988.3), (656, -1, 9190, 2005.5), (692, 1, 10000, 1993.7),
    (728, -1, 10000, 2009.9), (764, 1, 7332, 1988.3),
]  # fmt: skip


def _placed(frame, orders) -> list[tuple[int, int, int, float]]:
    bar = {int(t.value): i for i, t in enumerate(frame.index)}
    return [
        (
            bar[o.ts_init],
            1 if o.side.name == "BUY" else -1,
            int(o.quantity),
            round(float(o.price if o.order_type.name == "LIMIT" else o.avg_px), 2),
        )
        for o in orders
        if not o.is_reduce_only
    ]


def test_a_fixed_threshold_trades_exactly_as_the_rule_did_before_the_option() -> None:
    """The entry cross, the band-limit edge and strength sizing all read the
    threshold, so this run exercises every call site. The control is the
    dynamic mode on the same bars, which must place something differently, or
    the pin could not tell the modes apart."""
    frame = _frame(800, shocks=True)
    options = {**LOTS, "sizing": "strength", "entry": "band_limit"}
    orders, _, trace = _run(frame, **options)
    assert _placed(frame, orders) == BEFORE
    assert {t[4] for t in trace} == {(THRESHOLD, THRESHOLD)}
    dynamic, _, _ = _run(frame, **options, **DYNAMIC)
    assert _placed(frame, dynamic) != BEFORE


def test_the_blended_threshold_lies_between_the_frames_and_follows_the_weight() -> None:
    """A convex combination: never outside the frames' own thresholds, and
    nearer the frame whose weight rose. Equal weights are the control, giving
    the plain mean."""
    per = [1.5, 3.0, 2.2]
    for w in ([1 / 3] * 3, [0.7, 0.2, 0.1], [0.05, 0.9, 0.05]):
        assert min(per) <= blend(per, w) <= max(per)
    assert blend(per, [1 / 3] * 3) == pytest.approx(sum(per) / 3)
    assert blend(per, [0.2, 0.6, 0.2]) > blend(per, [0.4, 0.2, 0.4])


def _scored(stretches: list[float]) -> Frame:
    """A frame whose record carries `stretches` as its oriented-stretch column."""
    from collections import deque

    from nautilus_trader.indicators.volatility import BollingerBands

    return Frame(
        interval="15m",
        bar_type=_config().bar_type,
        bands=BollingerBands(50, 2.0),
        roc=None,
        record=deque((0.0, s, 0.0, 0.0, i) for i, s in enumerate(stretches)),
    )


def test_a_frame_with_wider_stretches_gets_a_higher_threshold() -> None:
    """Control: two frames holding the same distribution get the same threshold,
    so the gap is the width and not the frame's position."""
    rng = random.Random(11)
    calm = [rng.gauss(0, 1.0) for _ in range(2_000)]
    wide = [2.0 * x for x in calm]
    q = (0.975,)
    assert _scored(wide).quantiles(q, 0.0)[0] > _scored(calm).quantiles(q, 0.0)[0]
    assert _scored(calm).quantiles(q, 0.0) == _scored(list(calm)).quantiles(q, 0.0)


def _decided_bounds(frame: Frame, **kw) -> tuple[float, float]:
    """The bounds a one-frame strategy reads once its attention is warm."""
    strategy = Zma(_config(timeframes=("15m",), **({"min_scored": 3} | kw)))
    only = next(iter(strategy.frames.values()))
    only.record, only.reading = frame.record, Reading(0, 0, 0)
    long_at, short_at, _ = strategy.bounds([only], [1.0])
    return long_at, short_at


def test_the_floor_binds_on_a_flat_window() -> None:
    """A dead-quiet window must not turn every wick into a signal. Controls:
    without the floor the raw quantile shows through, and a wide window sits
    above the floor untouched."""
    flat = _scored([0.1, -0.1] * 200)
    assert _decided_bounds(flat, **DYNAMIC) == (1.0, 1.0)
    assert _decided_bounds(flat, **DYNAMIC, threshold_floor=0.0)[0] == pytest.approx(0.1)
    wide = _scored([3.0, -3.0] * 200)
    assert _decided_bounds(wide, **DYNAMIC) == pytest.approx((3.0, 3.0))
    assert _decided_bounds(flat, **SIGNED) == (1.0, 1.0)


def test_attention_still_warming_reads_the_fixed_threshold() -> None:
    """Under `min_scored` rows the weights are 1/n and the rule reads
    `threshold`. The warm reading of the same record is the control that the
    record moves it at all."""
    wide = _scored([3.0, -3.0] * 200)
    assert _decided_bounds(wide, min_scored=500, **DYNAMIC) == (THRESHOLD, THRESHOLD)
    assert _decided_bounds(wide, **DYNAMIC) == pytest.approx((3.0, 3.0))


def _threshold_at(frame, ts) -> tuple[float, float]:
    _, _, trace = _run(frame, timeframes=("1h",), **DYNAMIC)
    return {t[0]: t[4] for t in trace}[ts]


def test_the_threshold_never_reads_the_forming_bar_and_reads_a_closed_one() -> None:
    """At hh:30 the hour is forming: widening its 15-minute highs and lows must
    leave the threshold alone. Widening a closed hour already in the scored
    record must move it, the control that the threshold reads bars at all."""
    frame = _frame(600, shocks=True)
    at = 401
    ts = int(frame.index[at].value)
    base = _threshold_at(frame, ts)
    assert base != (THRESHOLD, THRESHOLD), "attention never warmed, so nothing was read"

    forming = frame.copy()
    for i in (at - 1, at):
        forming.iloc[i, forming.columns.get_loc("high")] += 9.0
        forming.iloc[i, forming.columns.get_loc("low")] -= 9.0
    assert _threshold_at(forming, ts) == base

    closed = frame.copy()
    for i in range(at - 10, at - 6):
        closed.iloc[i, closed.columns.get_loc("high")] += 40.0
    assert _threshold_at(closed, ts) != base


def test_symmetric_signed_quantiles_keep_the_rule_antisymmetric() -> None:
    """On the mirrored chart the signed stretch negates, and its lower quantile
    is minus the original's upper. With `q_lower = 1 - q_upper` a decision on
    the mirror is the negated decision; the control, an asymmetric pair, must
    break that on some draw, or the test could not see the asymmetry."""
    rng = random.Random(3)
    history = [rng.gauss(0.3, 1.2) for _ in range(500)]

    def decided(cfg, readings, stretches):
        sign = -1.0 if cfg.combine == "fade" else 1.0
        lo, hi = (cfg.threshold_q_lower, cfg.threshold_q_upper)
        oriented = [sign * s for s in stretches]
        down, up = _scored(oriented).quantiles((lo, hi), sign)
        return [signal(net(r, cfg), *net_bounds(up, down, cfg)) for r in readings]

    readings = [Reading(*(rng.gauss(0, 2) for _ in range(3))) for _ in range(400)]
    for combine in ("fade", "follow"):
        even = _config(combine=combine, threshold_q_upper=0.9, threshold_q_lower=0.1, **SIGNED)
        got = decided(even, readings, history)
        mirrored = decided(even, [r.mirrored() for r in readings], [-s for s in history])
        assert mirrored == [-g for g in got]
        assert any(got), "nothing crossed, so the identity above is empty"
        odd = _config(combine=combine, threshold_q_upper=0.975, threshold_q_lower=0.25, **SIGNED)
        got = decided(odd, readings, history)
        mirrored = decided(odd, [r.mirrored() for r in readings], [-s for s in history])
        assert mirrored != [-g for g in got]


def test_a_series_that_dips_deeper_than_it_spikes_has_the_deeper_lower_bound() -> None:
    """Asymmetric tails give asymmetric bounds. The control is a symmetric
    series, whose bounds come out equal and opposite."""
    rng = random.Random(4)
    base = [abs(rng.gauss(0, 1.0)) for _ in range(2_000)]
    skewed = [-3.0 * x if i % 2 else x for i, x in enumerate(base)]
    sym = [-x if i % 2 else x for i, x in enumerate(base)]
    qs = (0.025, 0.975)
    down, up = _scored(skewed).quantiles(qs, 1.0)
    assert abs(down) > up > 0.0
    down, up = _scored(sym + [-x for x in sym]).quantiles(qs, 1.0)
    assert down == pytest.approx(-up)


def test_the_signed_mode_widens_one_side_and_a_fade_long_crosses_the_lower_bound() -> None:
    """A fade buys the dip, so its long bound is minus `down` and its short is
    `up`; a follow swaps them. The control is the symmetric mode, equal on both."""
    fade, follow = (_config(combine=c, **SIGNED) for c in ("fade", "follow"))
    assert net_bounds(2.0, -3.5, fade) == (3.5, 2.0)
    assert net_bounds(2.0, -3.5, follow) == (2.0, 3.5)
    skew = [x for i in range(400) for x in (1.5 + 0.001 * i, -3.0 - 0.001 * i)]
    long_at, short_at = _decided_bounds(_scored([-s for s in skew]), **SIGNED)
    assert long_at > short_at
    assert _decided_bounds(_scored([-s for s in skew]), **DYNAMIC)[0] == pytest.approx(
        _decided_bounds(_scored([-s for s in skew]), **DYNAMIC)[1]
    )


def test_threshold_options_are_checked_at_construction() -> None:
    """The defaults are the control that the checks admit anything."""
    assert _config().threshold_mode == "fixed"
    with pytest.raises(ValueError, match="threshold_mode"):
        _config(threshold_mode="adaptive")
    with pytest.raises(ValueError, match="threshold_q"):
        _config(threshold_q=1.0)
    with pytest.raises(ValueError, match="threshold_q_lower"):
        _config(threshold_q_lower=0.9, threshold_q_upper=0.85)
    with pytest.raises(ValueError, match="floor"):
        _config(threshold_floor=0.0, **SIGNED)
    assert _config(threshold_floor=0.0, **DYNAMIC).threshold_floor == 0.0


# ------------------------------------------------------------------ the trend

DAMP = {"trend": "damp"}


def test_trend_off_trades_exactly_as_the_rule_did_before_the_option() -> None:
    """`off` must ignore every trend field. The control is `damp` on the same
    bars with a small unit, which must place something differently."""
    frame = _frame(800, shocks=True)
    options = {**LOTS, "sizing": "strength", "entry": "band_limit"}
    orders, _, trace = _run(frame, **options, trend="off", trend_bars=100, trend_unit=0.05)
    assert _placed(frame, orders) == BEFORE
    assert {t[5] for t in trace} == {0.0}
    damped, _, _ = _run(frame, **options, **DAMP, trend_bars=10, trend_unit=1e-4)
    assert _placed(frame, damped) != BEFORE


def test_a_stretch_with_the_trend_is_damped_under_the_threshold() -> None:
    """A three-sigma dip fades long. With a downtrend the fade pays the trend
    on entry, so it is damped under 2.0. Controls: the same dip against an
    uptrend, with no trend, or with `trend="off"`, keeps its full 3.0."""
    dip, cfg = _stretched_down(0.0), _config(**DAMP)
    with_trend = net(dip, cfg, trend=-0.2)
    assert 0.0 < with_trend < THRESHOLD
    assert signal(with_trend, THRESHOLD) == 0
    assert net(dip, cfg, trend=0.2) == pytest.approx(3.0)
    assert net(dip, cfg, trend=0.0) == pytest.approx(3.0)
    assert net(dip, _config(), trend=-0.2) == pytest.approx(3.0)


def test_a_follow_is_damped_when_it_runs_against_the_trend() -> None:
    """A follow buys the spike, so a downtrend damps it, and an uptrend, the
    control, leaves it whole."""
    spike, cfg = _stretched_down(0.0).mirrored(), _config(combine="follow", **DAMP)
    assert net(spike, cfg, trend=-0.2) < THRESHOLD
    assert net(spike, cfg, trend=0.2) == pytest.approx(3.0)


def test_damping_is_continuous_monotone_and_never_a_veto() -> None:
    """A distance, never a veto: the factor falls smoothly as the trend
    strengthens against the side and stays above zero at any trend a market
    makes, here up to 10 bar ranges a bar, 100 units."""
    cfg = _config(**DAMP)
    trends = [-k * 0.001 for k in range(10_001)]
    factors = [damping(t, cfg) for t in trends]
    assert factors[0] == 1.0
    steps = [a - b for a, b in itertools.pairwise(factors)]
    assert min(steps) >= 0.0
    assert max(steps) < 0.011
    assert min(factors) > 0.0
    assert {damping(t, cfg) for t in (0.0, 0.5, 10.0)} == {1.0}, "a trend with the side damped it"


def test_trend_damping_keeps_the_rule_antisymmetric() -> None:
    """The short side reads the mirrored chart with the trend negated, so one
    code path damps both. A sign slip would show on some draw."""
    rng = random.Random(8)
    for combine in ("fade", "follow"):
        cfg = _config(combine=combine, momentum="cumsum", **DAMP)
        for _ in range(300):
            r = Reading(*(rng.gauss(0, 2) for _ in range(3)), rng.gauss(0, 0.2))
            trend = rng.gauss(0, 0.2)
            assert net(r.mirrored(), cfg, -trend) == pytest.approx(-net(r, cfg, trend))


def _drifting(n: int, step: float):
    """The shock series on a steady drift of `step` a bar."""
    import numpy as np

    frame = _frame(n, shocks=True)
    drift = step * np.arange(n)
    for col in ("open", "high", "low", "close"):
        frame[col] = frame[col] + drift
    return frame


def _trend_at(frame, ts) -> float:
    _, _, trace = _run(frame, timeframes=("15m", "4h"), **DAMP, trend_bars=10)
    return {t[0]: t[5] for t in trace}[ts]


def test_the_trend_never_reads_the_forming_4h_bar_and_reads_a_closed_one() -> None:
    """At 02:00 into a 4-hour block the block is forming: moving its 15-minute
    closes must leave the trend alone. Moving the close that ended the last
    block must move it, the control that the trend reads closes at all."""
    frame = _drifting(1_100, 0.05)
    at = 983
    stamp = frame.index[at]
    assert stamp.hour % 4 == 2
    assert stamp.minute == 0
    ts = int(stamp.value)
    base = _trend_at(frame, ts)
    assert base > 0.0, "the trend never warmed on a rising series"

    forming = frame.copy()
    for i in range(976, at + 1):
        forming.iloc[i, forming.columns.get_loc("close")] += 9.0
        forming.iloc[i, forming.columns.get_loc("high")] += 9.0
    assert _trend_at(forming, ts) == base

    closed = frame.copy()
    assert frame.index[975].hour % 4 == 0
    assert frame.index[975].minute == 0
    closed.iloc[975, closed.columns.get_loc("close")] += 9.0
    closed.iloc[975, closed.columns.get_loc("high")] += 9.0
    assert _trend_at(closed, ts) != base


def test_the_warm_pass_carries_the_trend_into_the_first_live_decision(tmp_path) -> None:
    """The trend fit is registered, so history warms it like the bands. The
    streamed run over the same bars must read the same trend at the first live
    bar. The control is the warm pass off: 40 hourly bars is longer than the
    30 live hours, so it never warms and reads 0.0 throughout."""
    full = _drifting(1_120, 0.05)
    history, live = full.iloc[:1_000], full.iloc[1_000:]
    kw = {**WARM, **DAMP, "trend_bars": 40}
    _, _, warm = _run(live, history=history, catalog_dir=tmp_path, **kw)
    _, _, streamed = _run(full, warm=False, **kw)
    first = warm[0][0]
    assert warm[0][5] != 0.0
    assert warm[0][5] == pytest.approx({t[0]: t[5] for t in streamed}[first])
    _, _, cold = _run(live, warm=False, **kw)
    assert cold
    assert {t[5] for t in cold} == {0.0}


def test_trend_options_are_checked_at_construction() -> None:
    """The defaults are the control that the checks admit anything."""
    assert Zma(_config()).config.trend == "off"
    with pytest.raises(ValueError, match="trend"):
        Zma(_config(trend="veto"))
    with pytest.raises(ValueError, match="trend_unit"):
        Zma(_config(trend_unit=0.0))


# --------------------------------------------------------- the score lookback

BARS = {"score_mode": "bars"}


def test_a_calendar_lookback_trades_exactly_as_the_rule_did_before_the_option() -> None:
    """`days` must ignore `score_bars`. The control is `bars` on the same
    series, which trims the 15m record to 200 rows and trades differently."""
    frame = _frame(800, shocks=True)
    options = {**LOTS, "sizing": "strength", "entry": "band_limit"}
    orders, _, _ = _run(frame, **options, score_mode="days", score_bars=(("15m", 50), ("1h", 50)))
    assert _placed(frame, orders) == BEFORE
    by_bars, _, _ = _run(frame, **options, **BARS)
    assert _placed(frame, by_bars) != BEFORE


def test_a_bar_lookback_keeps_exactly_each_frames_own_count() -> None:
    """The control is the calendar lookback on the same bars, whose 15m
    record holds four rows per 1h row instead."""
    counts = (("15m", 90), ("1h", 40))
    _run(_frame(1_200, shocks=True), warm=False, score_mode="bars", score_bars=counts)
    _, state, _ = _run.last
    assert {k: len(rows) for k, (_, rows) in state.items()} == dict(counts)
    _run(_frame(1_200, shocks=True), warm=False, score_days=3.0)
    _, days, _ = _run.last
    assert len(days["15m"][1]) == pytest.approx(4 * len(days["1h"][1]), abs=4)


def _no_skill_weights(sizes: dict[str, int], draws: int, seed: int) -> list[list[float]]:
    """The production score and softmax on records whose stretch and next move
    are independent: every frame has no skill, and differs only in its rows."""
    import numpy as np

    rng = np.random.default_rng(seed)
    out = []
    for _ in range(draws):
        scores = []
        for n in sizes.values():
            frame = _scored([0.0] * n)
            frame.record = type(frame.record)(
                (float(x), 0.0, 0.0, float(y), i)
                for i, (x, y) in enumerate(rng.standard_normal((n, 2)))
            )
            scores.append(frame.score(0))
        out.append(weights(scores, _config().temperature))
    return out


def test_equal_bar_counts_give_every_frame_the_same_chance_to_lead() -> None:
    """A no-skill Spearman over n rows has sd ~1/sqrt(n - 1): over 30 days the
    4h frame's is 0.075 against 15m's 0.019, so the softmax hands the noisiest
    frame the lead. Measured on 1,000 draws: 4h leads 0.41-0.43 under `days`
    with 1.66x the 15m weight's sd; under 200 bars each, 0.33-0.34 and even sd."""
    import numpy as np

    days = np.array(_no_skill_weights({"15m": 2_880, "1h": 720, "4h": 180}, 1_000, 1))
    bars = np.array(_no_skill_weights({"15m": 200, "1h": 200, "4h": 200}, 1_000, 2))
    days_lead = np.bincount(days.argmax(axis=1), minlength=3) / len(days)
    bars_lead = np.bincount(bars.argmax(axis=1), minlength=3) / len(bars)
    assert days_lead[2] > 0.38, days_lead
    assert np.all(np.abs(bars_lead - 1 / 3) < 0.05), bars_lead
    days_sd, bars_sd = days.std(axis=0), bars.std(axis=0)
    assert days_sd[2] > 1.4 * days_sd[0], days_sd
    assert bars_sd.max() / bars_sd.min() < 1.15, bars_sd


def test_score_options_are_checked_at_construction() -> None:
    """The defaults are the control that the checks admit anything."""
    assert _config().score_mode == "days"
    assert _config(**BARS).score_bars == (("15m", 200), ("1h", 200), ("4h", 200))
    with pytest.raises(ValueError, match="score_mode"):
        _config(score_mode="weeks")
    with pytest.raises(ValueError, match="4h"):
        _config(**BARS, score_bars=(("15m", 200), ("1h", 200)))
    with pytest.raises(ValueError, match="min_scored"):
        _config(**BARS, score_bars=(("15m", 10), ("1h", 200), ("4h", 200)))


def test_a_bar_lookback_warms_the_longest_frames_count_in_time() -> None:
    """200 4h bars plus the band's 52 is 252 x 4h, stretched by 7/5 for weekends:
    58.8 days, 5,645 15m bars. The control is `days`, 30 days plus the same 52."""
    four_h, week = 14_400.0, 7 / 5
    assert Zma(_config(**BARS)).warm_seconds() == pytest.approx(252 * four_h * week)
    assert Zma(_config()).warm_seconds() == pytest.approx(30 * 86_400 + 52 * four_h * week)


# ------------------------------------------------------------ cumsum momentum

CUMSUM = {"momentum": "cumsum"}


def test_momentum_off_trades_exactly_as_the_rule_did_before_cumsum() -> None:
    """`off` must ignore `slope_bars` and build no `RateOfChange`. The control
    is `cumsum` on the same bars, which must place something differently."""
    frame = _frame(800, shocks=True)
    options = {**LOTS, "sizing": "strength", "entry": "band_limit"}
    orders, _, _ = _run(frame, **options, momentum="off", slope_bars=37)
    assert _placed(frame, orders) == BEFORE
    summed, _, _ = _run(frame, **options, **CUMSUM)
    assert _placed(frame, summed) != BEFORE


def test_the_warm_pass_carries_cumsum_into_the_first_live_decision(tmp_path) -> None:
    """The `RateOfChange` is registered with the bands, so history warms it and
    the frames go live holding the reading a streamed run reaches. The control
    is that the reading is not zero, or equality would hold on a dead term;
    the drift gives the hourly closes one, which the plain wiggle repeats away."""
    full = _drifting(1_120, 0.05)
    history, live = full.iloc[:1_000], full.iloc[1_000:]
    _run(live, history=history, catalog_dir=tmp_path, **WARM, **CUMSUM)
    (warm, _), _, _ = _run.last
    _run(history, warm=False, **WARM, **CUMSUM)
    _, streamed, _ = _run.last
    for interval in ("15m", "1h"):
        assert warm[interval][0] == streamed[interval][0], interval
        assert warm[interval][0].cumsum != 0.0, interval


def test_the_removed_slope_values_refuse_at_construction() -> None:
    """`channel` and `close` were the regression slopes, removed because they
    lag; a stale config naming one must fail loudly, not trade `off`."""
    assert Zma(_config(**CUMSUM)).config.momentum == "cumsum"
    for gone in ("channel", "close"):
        with pytest.raises(ValueError, match="momentum"):
            Zma(_config(momentum=gone))


# ------------------------------------------------------------ the FOCuS regime

FOCUS = {"regime": "focus"}


def _statistic(returns: list[float]) -> float:
    """FOCuS after `returns`, fed as closes from gold's price."""
    from till_infinity.indicators.focus import Focus

    focus, close = Focus(), 2000.0
    focus.update_raw(close)
    for r in returns:
        close *= math.exp(r)
        focus.update_raw(close)
    return focus.statistic


def _stable(n: int, seed: int) -> list[float]:
    rng = random.Random(seed)
    return [rng.gauss(0.0, 0.004) for _ in range(n)]


#: Seeds per regime test: one draw of a null is a point, not a distribution.
DRAWS = 40


def test_a_stable_mean_reads_little_follow_and_fades_a_dip() -> None:
    """300 4h returns with no change in the mean: the median p is near 0 and
    a three-sigma dip leans long, the fade, on nearly every draw. The control
    is the planted shift below, which must lean the same dip short."""
    cfg = _config(**FOCUS)
    ps = sorted(regime_p(_statistic(_stable(300, seed)), cfg) for seed in range(DRAWS))
    assert ps[DRAWS // 2] < 0.2, ps
    faded = sum(net(_stretched_down(0.0), cfg, p=p) > 0.0 for p in ps)
    assert faded >= 0.9 * DRAWS, faded


def test_a_planted_mean_shift_drives_p_toward_one_and_the_dip_is_followed() -> None:
    """The same returns with a one-sigma rise in the mean for the last 100:
    the median p passes 0.85 and the dip, a move against the new drift,
    leans short, the follow, on nearly every draw rather than fading."""
    cfg = _config(**FOCUS)
    ps = sorted(
        regime_p(_statistic(_stable(200, s) + [r + 0.004 for r in _stable(100, s + DRAWS)]), cfg)
        for s in range(DRAWS)
    )
    assert ps[DRAWS // 2] > 0.85, ps
    followed = sum(net(_stretched_down(0.0), cfg, p=p) < 0.0 for p in ps)
    assert followed >= 0.9 * DRAWS, followed


def test_p_mixes_fade_and_follow_continuously_and_meets_both_at_the_ends() -> None:
    """A distance, never a veto: the net moves by at most the step times the
    fade-follow gap, and p = 0 and p = 1 equal the plain `fade` and `follow`
    rules, the control that the mix spans both. p itself is continuous in
    the statistic and stays below 1."""
    cfg = _config(**FOCUS)
    dip = _stretched_down(0.0)
    fade, follow = net(dip, _config(combine="fade")), net(dip, _config(combine="follow"))
    assert net(dip, cfg, p=0.0) == pytest.approx(fade)
    assert net(dip, cfg, p=1.0) == pytest.approx(follow)
    values = [net(dip, cfg, p=k / 1000) for k in range(1001)]
    gap = abs(fade - follow)
    assert max(abs(a - b) for a, b in itertools.pairwise(values)) <= gap / 1000 + 1e-12
    ps = [regime_p(k * 0.01, cfg) for k in range(10_001)]
    assert ps[0] == 0.0
    assert max(b - a for a, b in itertools.pairwise(ps)) < 0.01 / cfg.focus_scale + 1e-12
    assert min(b - a for a, b in itertools.pairwise(ps)) >= 0.0
    assert ps[-1] < 1.0


def test_the_regime_keeps_the_rule_antisymmetric() -> None:
    """p is one number for both sides, so the short is the mirrored long at
    any p, with momentum and trend damping in the path as well."""
    rng = random.Random(9)
    cfg = _config(**FOCUS, **CUMSUM, **DAMP)
    for _ in range(500):
        r = Reading(*(rng.gauss(0, 2) for _ in range(3)), rng.gauss(0, 0.2))
        trend, p = rng.gauss(0, 0.2), rng.random()
        assert net(r.mirrored(), cfg, -trend, p) == pytest.approx(-net(r, cfg, trend, p))
    fade = leaning(_stretched_down(0.0), cfg, 0.0, "fade")
    assert fade > 0.0, "control: the draws above include a side with strength"


def test_regime_off_trades_exactly_as_the_rule_did_before_the_option() -> None:
    """`off` must ignore every focus field and record p = 0. The control is
    `focus` on the same bars with a small scale, which must place differently."""
    frame = _frame(800, shocks=True)
    options = {**LOTS, "sizing": "strength", "entry": "band_limit"}
    orders, _, trace = _run(frame, **options, regime="off", focus_scale=0.1, focus_window=10)
    assert _placed(frame, orders) == BEFORE
    assert {t[6][1] for t in trace} == {0.0}
    mixed, _, mixed_trace = _run(frame, **options, **FOCUS, focus_scale=0.1)
    assert max(t[6][1] for t in mixed_trace) > 0.5
    assert _placed(frame, mixed) != BEFORE


def _regime_at(frame, ts) -> tuple[float, float]:
    _, _, trace = _run(frame, timeframes=("15m", "4h"), **FOCUS)
    return {t[0]: t[6] for t in trace}[ts]


def test_the_regime_never_reads_the_forming_4h_bar_and_reads_a_closed_one() -> None:
    """At 02:00 into a 4-hour block the block is forming: moving its 15-minute
    closes must leave the statistic and p alone. Moving the close that ended
    the last block must move them, the control that FOCuS reads closes at all."""
    frame = _drifting(1_100, 0.05)
    at = 983
    stamp = frame.index[at]
    assert stamp.hour % 4 == 2
    assert stamp.minute == 0
    ts = int(stamp.value)
    base = _regime_at(frame, ts)
    assert base[0] > 0.0, "FOCuS never warmed"

    forming = frame.copy()
    for i in range(976, at + 1):
        forming.iloc[i, forming.columns.get_loc("close")] += 9.0
        forming.iloc[i, forming.columns.get_loc("high")] += 9.0
    assert _regime_at(forming, ts) == base

    closed = frame.copy()
    assert frame.index[975].hour % 4 == 0
    assert frame.index[975].minute == 0
    closed.iloc[975, closed.columns.get_loc("close")] += 9.0
    closed.iloc[975, closed.columns.get_loc("high")] += 9.0
    assert _regime_at(closed, ts) != base


def test_regime_options_are_checked_at_construction() -> None:
    """The defaults are the control that the checks admit anything."""
    assert Zma(_config()).config.regime == "off"
    assert Zma(_config(**FOCUS)).config.focus_scale == pytest.approx(17.312, abs=1e-3)
    with pytest.raises(ValueError, match="regime"):
        Zma(_config(regime="hmm"))
    with pytest.raises(ValueError, match="focus_scale"):
        Zma(_config(**FOCUS, focus_scale=0.0))
