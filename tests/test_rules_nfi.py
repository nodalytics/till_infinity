"""NFI V2, V3 and V6 trade what their research ports trade, on a walk both can read.

`EXPECTED` is `quant-research` `research/ideas/nfi_book_parity.py`'s research arm on `walk()`,
with the 1h frame built from 5m bars and the custom exit's peak on closed highs: the two places
production differs from the published backtest. A failure here means the port has drifted.
"""

from __future__ import annotations

import math
import random
from decimal import Decimal

import pytest
from nautilus_trader.model.data import BarType

from till_infinity.strategies.nfi import nfi_v2, nfi_v3, nfi_v6
from till_infinity.strategies.nfi._nfi import HOUR, STEP, Frame

T0 = 1_699_999_200
SEED, BARS = 9, 10_000
#: Candles taken out of the feed, which the frame must fold back in flat.
GAPS = 6
VERSIONS = {"v2": nfi_v2, "v3": nfi_v3, "v6": nfi_v6}
#: (entry candle, exit candle, reason) as candle indices from `T0`.
EXPECTED: dict[str, list[tuple[int, int, str]]] = {
    "v2": [
        (2454, 2525, "signal"),
        (2831, 2919, "signal"),
        (3289, 3404, "signal"),
        (3477, 3865, "signal"),
        (4260, 4285, "signal"),
        (4391, 4651, "signal"),
        (5275, 5322, "signal"),
        (6009, 6262, "signal"),
        (6292, 6340, "signal"),
        (7782, 7813, "signal"),
    ],
    "v3": [
        (2455, 2526, "signal"),
        (4579, 4657, "signal"),
        (6293, 6342, "signal"),
        (8004, 8059, "target_profit_u_1"),
    ],
    "v6": [
        (2508, 2526, "signal_profit_u_e_1"),
        (4261, 4288, "signal_profit_u_e_1"),
        (4574, 4706, "signal_stoploss_u_1"),
        (5296, 5326, "signal_profit_u_e_1"),
        (6293, 6354, "signal_stoploss_u_1"),
        (7401, 7416, "signal_profit_u_1"),
        (7783, 7813, "signal_profit_u_e_1"),
    ],
}
#: Where production may differ, and why. The port reads profit at the next open, production at
#: the deciding close: here 0.0202 against 0.0197 at the 2% band edge, so one candle later.
CONVENTION: dict[str, dict[int, tuple[int, str]]] = {"v6": {7401: (7417, "signal_profit_u_1")}}


def walk() -> list[tuple[int, float, float, float, float, float]]:
    """A 5m walk with drift regimes, rare crashes on heavy volume, and opens off the last close."""
    rng = random.Random(SEED)
    price, drift, out = 40.0, 0.0, []
    for i in range(BARS):
        if i % 1500 == 0:
            drift = rng.choice([0.0004, 0.0002, -0.0001, 0.0003])
        r = drift + rng.gauss(0, 0.004)
        if rng.random() < 0.004:
            r -= rng.uniform(0.02, 0.06)
        o = price * (1 + rng.gauss(0, 0.0003))
        c = o * math.exp(r)
        h = max(o, c) * (1 + abs(rng.gauss(0, 0.002)))
        lo = min(o, c) * (1 - abs(rng.gauss(0, 0.002)))
        v = math.exp(rng.gauss(8, 0.6)) * (3 if r < -0.01 else 1)
        price = c
        # On the instrument's grid, so the engine and the research port read the same numbers.
        out.append(
            (T0 + STEP * i, round(o, 2), round(h, 2), round(lo, 2), round(c, 2), round(v, 6))
        )
    drop = set(random.Random(SEED + 1).sample(range(3000, BARS), GAPS))
    return [row for i, row in enumerate(out) if i not in drop]


def _run(version: str, bars=None, bar_spec: str = "5-MINUTE"):
    import pandas as pd
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import USDT
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.objects import Money
    from nautilus_trader.persistence.wranglers import BarDataWrangler
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    instrument = TestInstrumentProvider.btcusdt_binance()
    engine.add_venue(
        venue=instrument.id.venue,
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=USDT,
        starting_balances=[Money(10_000_000, USDT)],
    )
    engine.add_instrument(instrument)
    bar_type = BarType.from_str(f"{instrument.id}-{bar_spec}-LAST-EXTERNAL")
    rows = walk() if bars is None else bars
    frame = pd.DataFrame(
        [r[1:] for r in rows],
        columns=["open", "high", "low", "close", "volume"],
        index=pd.to_datetime([r[0] + STEP for r in rows], unit="s", utc=True),
    )
    engine.add_data(BarDataWrangler(bar_type, instrument).process(frame))
    module = VERSIONS[version]
    cls = getattr(module, f"Nfi{version.upper()}")
    config = getattr(module, f"Nfi{version.upper()}Config")
    strategy = cls(
        config(instrument_id=instrument.id, bar_type=bar_type, trade_size=Decimal("0.01"), risk=0.0)
    )
    engine.add_strategy(strategy)
    engine.run()
    return engine, strategy


def _trades(engine) -> list[dict]:
    from nautilus_trader.model.enums import OrderSide

    fills = sorted(
        (o for o in engine.cache.orders() if o.is_closed and o.filled_qty > 0),
        key=lambda o: o.ts_last,
    )
    out, entry = [], None
    for order in fills:
        if order.side == OrderSide.BUY:
            entry = order
            continue
        why = next((t.split("=", 1)[1] for t in order.tags or [] if t.startswith("why=")), "")
        if entry is not None and why:
            out.append({"entry": entry, "exit": order, "why": why})
        entry = None
    return out


@pytest.fixture(scope="module")
def runs():
    return {version: _run(version) for version in VERSIONS}


@pytest.mark.parametrize("version", list(VERSIONS))
def test_each_version_trades_what_its_research_port_trades(runs, version):
    """Same entry candle, same exit candle, same reason. A drifted threshold, a lag off by one
    or a column read on the wrong frame moves at least one of the three."""
    engine, _ = runs[version]
    got = [
        (
            (t["entry"].ts_last // 10**9 - T0) // STEP,
            (t["exit"].ts_last // 10**9 - T0) // STEP,
            t["why"],
        )
        for t in _trades(engine)
    ]
    assert EXPECTED[version], "an empty expectation would pass a rule that never trades"
    moved = CONVENTION.get(version, {})
    want = [(e, *moved[e]) if e in moved else (e, x, why) for e, x, why in EXPECTED[version]]
    assert got == want


@pytest.mark.parametrize("version", list(VERSIONS))
def test_an_entry_fills_at_the_deciding_close_not_the_next_open(runs, version):
    """The research port enters at the next open; a bar-fed engine fills at the close of the
    candle that decided. The walk's opens sit off the last close, so the two are told apart."""
    engine, _ = runs[version]
    bars = {t: (o, c) for t, o, _, _, c, _ in walk()}
    trades = _trades(engine)
    assert trades
    for trade in trades:
        decided = trade["entry"].ts_last // 10**9 - STEP
        close = bars[decided][1]
        filled = float(trade["entry"].avg_px)
        assert filled == pytest.approx(close, abs=0.01)
    gaps = [abs(bars[t + STEP][0] - bars[t][1]) for t in bars if t + STEP in bars]
    assert max(gaps) > 0.01, "the walk cannot tell a close from the next open"


def test_a_missing_candle_is_folded_flat_and_shifts_the_windows():
    """freqtrade fills a gap with flat candles at the last close and zero volume; without the
    fill every rolling window after the gap reads a different set of candles."""
    rows = [(T0 + STEP * i, 10.0 + i, 10.5 + i, 9.5 + i, 10.2 + i, 100.0) for i in range(40)]
    gapped = rows[:20] + rows[23:]
    filled, raw = Frame(), Frame(fill=False)
    for row in gapped:
        filled.update_raw(*row)
        raw.update_raw(*row)
    assert filled.filled == 3
    assert raw.filled == 0
    flat = [r for r in filled.rows if r["t"] in {T0 + STEP * i for i in (20, 21, 22)}]
    assert [(r["o"], r["h"], r["l"], r["c"], r["v"]) for r in flat] == [
        (29.2, 29.2, 29.2, 29.2, 0.0)
    ] * 3
    assert filled.now["volume_mean_30"] == 90.0
    assert raw.now["volume_mean_30"] == 100.0


def test_a_repeated_candle_is_ignored():
    frame = Frame()
    frame.update_raw(T0, 1.0, 1.0, 1.0, 1.0, 1.0)
    frame.update_raw(T0, 2.0, 2.0, 2.0, 2.0, 2.0)
    assert not frame.fresh
    assert frame.now["c"] == 1.0


def test_the_hour_joins_on_its_closing_candle():
    """freqtrade merges the 1h candle opened at T into the 5m row opened at T + 55m."""
    frame = Frame()
    changed = []
    previous = None
    for t, *ohlcv in walk()[: 12 * 300]:
        frame.update_raw(t, *ohlcv)
        now = frame.now["ema_12_1h"]
        if not math.isnan(now) and now != previous:
            changed.append(t % HOUR)
        previous = now
    assert changed
    assert set(changed) == {HOUR - STEP}


@pytest.mark.parametrize("version", list(VERSIONS))
def test_a_bar_that_is_not_five_minutes_is_refused(version):
    """Every threshold and the 1h frame are set on 5m candles; on 15m the rule would trade a
    different rule under its name. The control is the 5m run above, which trades."""
    rows = [(T0 + 900 * i, 10.0, 10.5, 9.5, 10.2, 100.0) for i in range(50)]
    _, strategy = _run(version, bars=rows, bar_spec="15-MINUTE")
    assert strategy.counts["bars"] == 0
    assert not strategy.frame.has_inputs


def test_the_rules_are_registered_and_not_traded_by_default():
    from till_infinity.node import desks
    from till_infinity.strategies._leaves import BY_RULE

    for version, module in VERSIONS.items():
        leaf = BY_RULE[f"nfi_{version}"]
        assert leaf.strategy is getattr(module, f"Nfi{version.upper()}")
        assert f"nfi_{version}" not in desks.rules()


def test_the_warm_up_read_at_start_is_enough_to_initialise_the_frame():
    """`WARM_BARS` 5m bars fill `ema_200_1h`; without them a desk added by the universe scan,
    or restarted, waits 8.3 days of live bars before its first entry. The control: 2,300 do not."""
    from till_infinity.strategies.nfi._nfi import STEP, WARM_BARS, Frame

    def fed(n: int) -> bool:
        frame = Frame()
        for i in range(n):
            frame.update_raw(i * STEP, 100.0, 101.0, 99.0, 100.0, 1.0)
        return frame.initialized

    assert fed(WARM_BARS)
    assert not fed(2_300)


def test_an_nfi_desk_asks_for_its_warm_up_at_start_a_page_at_a_time():
    """A venue answers at most `PAGE` bars from `start`; one request for 2,500 returned the
    oldest 1,000 and a five-day gap the frame would have filled with flat bars. Pages
    are contiguous, each asked after the last is read, the last open-ended to now."""
    from datetime import UTC, datetime
    from itertools import pairwise
    from types import SimpleNamespace

    from nautilus_trader.model.data import BarType

    from till_infinity.strategies._warm import PAGE
    from till_infinity.strategies.nfi import _nfi
    from till_infinity.strategies.nfi.nfi_v2 import NfiV2Config

    bar_type = BarType.from_str("ETHUSDT.BINANCE-5-MINUTE-LAST-EXTERNAL")
    asked: list = []
    desk = SimpleNamespace(
        config=NfiV2Config(instrument_id=bar_type.instrument_id, bar_type=bar_type),
        cache=SimpleNamespace(instrument=lambda _: object(), positions_open=lambda **_: []),
        id=None,
        clock=SimpleNamespace(utc_now=lambda: datetime(2026, 12, 25, tzinfo=UTC)),
        frame=_nfi.Frame(),
        register_indicator_for_bars=lambda *a: None,
        subscribe_bars=lambda *a: None,
        request_bars=lambda bt, start, end=None, limit=0, callback=None: (
            asked.append((start, end, limit)),
            callback and callback(None),
        ),
    )
    _nfi.start(desk, "nfi_v2")
    assert sum(limit for _, _, limit in asked) == _nfi.WARM_BARS
    assert max(limit for _, _, limit in asked) <= PAGE
    for (_, end, _), (start, _, _) in pairwise(asked):
        assert start == end
    assert asked[-1][1] is None


@pytest.mark.parametrize("warm", [True, False], ids=["seeded", "control_cold"])
def test_a_desk_handed_a_warm_frame_reads_no_history_and_decides_its_last_candle(warm):
    """The screener's copy starts a spawned desk: no history is asked for, and the candle the
    screener fired on is decided at start. A cold frame - the control - asks and decides none."""
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from till_infinity.strategies.nfi import _nfi

    frame = _nfi.Frame()
    for row in walk()[: 2500 if warm else 10]:
        frame.update_raw(*row)
    bar_type = BarType.from_str("ETHUSDT.BINANCE-5-MINUTE-LAST-EXTERNAL")
    asked, decided = [], []
    desk = SimpleNamespace(
        config=nfi_v2.NfiV2Config(instrument_id=bar_type.instrument_id, bar_type=bar_type),
        cache=SimpleNamespace(instrument=lambda _: object(), positions_open=lambda **_: []),
        id=None,
        clock=SimpleNamespace(utc_now=lambda: datetime(2026, 12, 25, tzinfo=UTC)),
        frame=frame,
        counts=dict.fromkeys(_nfi.COUNTS, 0),
        decide=decided.append,
        register_indicator_for_bars=lambda *a: None,
        subscribe_bars=lambda *a: None,
        request_bars=lambda *a, **k: asked.append(a),
    )
    _nfi.start(desk, "nfi_v2")
    assert frame.initialized is warm
    if warm:
        assert (asked, decided) == ([], [frame.now["c"]])
    else:
        assert asked
        assert decided == []
