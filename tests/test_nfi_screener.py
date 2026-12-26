"""The NFI screener fires on the bars a live desk enters on, and a desk it spawns trades the same.

`fixtures/bybit_spot_5m.csv.gz` is 14 days of recorded Bybit spot 5m candles on ten coins of
the main scan, chosen for firing often; the frame needs 8.3 of the days to warm. Two engines
read it: one runs a desk per rule and coin all along, as the scan's desks do today; the other
runs the screener and the universe controller, which spawn a desk only on a fired entry.
"""

from __future__ import annotations

import bisect
import csv
import gzip
import math
import os
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

import msgspec
import pytest

from till_infinity.strategies.nfi import _nfi
from till_infinity.strategies.nfi._nfi import STEP, Frame
from till_infinity.strategies.nfi._screener import SIGNALS
from till_infinity.utils import topics

VENUE = "BYBIT"
FIXTURE = Path(__file__).parent / "fixtures" / "bybit_spot_5m.csv.gz"
RULES = tuple(SIGNALS)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in [k for k in os.environ if k.startswith(("TRADING_", "TILL_"))]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TRADING_VENUES", VENUE)
    monkeypatch.setenv("TRADING_STRATEGIES", " ".join(RULES))
    monkeypatch.setenv(f"TRADING_SCAN_{VENUE}", "1")
    monkeypatch.setenv("TRADING_SCAN_RULES", ",".join(RULES))
    monkeypatch.setenv("TRADING_SCAN_SCREEN", "1")
    monkeypatch.setenv("TRADING_DESKS_PER_CORE", "1000")


def candles() -> dict[str, list[tuple[int, float, float, float, float, float]]]:
    out: dict[str, list] = defaultdict(list)
    with gzip.open(FIXTURE, "rt") as fh:
        for row in csv.DictReader(fh):
            values = (row[k] for k in ("open", "high", "low", "close", "volume"))
            out[f"{row['symbol']}-SPOT"].append((int(row["open_time"]), *map(float, values)))
    return dict(out)


def _decimals(rows) -> int:
    return max(-Decimal(repr(x)).as_tuple().exponent for r in rows for x in r[1:5])


def _instrument(symbol: str, precision: int):
    from nautilus_trader.model.currencies import USDT
    from nautilus_trader.model.enums import CurrencyType
    from nautilus_trader.model.identifiers import InstrumentId
    from nautilus_trader.model.identifiers import Symbol as Sym
    from nautilus_trader.model.instruments import CurrencyPair
    from nautilus_trader.model.objects import Currency, Price, Quantity

    base = symbol.removesuffix("USDT-SPOT")
    return CurrencyPair(
        instrument_id=InstrumentId.from_str(f"{symbol}.{VENUE}"),
        raw_symbol=Sym(symbol.removesuffix("-SPOT")),
        base_currency=Currency(base, 2, 0, base, CurrencyType.CRYPTO),
        quote_currency=USDT,
        price_precision=precision,
        size_precision=2,
        price_increment=Price(10**-precision, precision),
        size_increment=Quantity(0.01, 2),
        lot_size=None,
        max_quantity=None,
        min_quantity=Quantity(0.01, 2),
        max_notional=None,
        min_notional=None,
        max_price=None,
        min_price=None,
        margin_init=Decimal(0),
        margin_maint=Decimal(0),
        maker_fee=Decimal("0.001"),
        taker_fee=Decimal("0.001"),
        ts_event=0,
        ts_init=0,
    )


def seats(symbols: list[str]):
    """An actor publishing the main scan's active set once, as the scanner's first sweep does."""
    from nautilus_trader.common.actor import Actor

    class Publisher(Actor):
        def on_start(self) -> None:
            msg = {"venue": VENUE, "set": "", "claims": False, "instruments": symbols}
            topics.publish(self, topics.UNIVERSE, msg)

    return Publisher()


def _run(data: dict, *, screened: bool):
    """One engine over `data`: always-on desks, or the screener and the controller."""
    import pandas as pd
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import ImportableControllerConfig, LoggingConfig
    from nautilus_trader.model.currencies import USDT
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.objects import Money
    from nautilus_trader.persistence.wranglers import BarDataWrangler

    from till_infinity.node import desks
    from till_infinity.node.universe import UniverseController, UniverseControllerConfig
    from till_infinity.strategies.nfi._screener import Screener

    controller = ImportableControllerConfig(
        controller_path=f"{UniverseController.__module__}:{UniverseController.__name__}",
        config_path=f"{UniverseControllerConfig.__module__}:{UniverseControllerConfig.__name__}",
        config={"venues": [VENUE]},
    )
    engine = BacktestEngine(
        BacktestEngineConfig(
            trader_id="TEST-001",
            logging=LoggingConfig(bypass_logging=True),
            controller=controller if screened else None,
        )
    )
    engine.add_venue(
        venue=Venue(VENUE),
        oms_type=OmsType.NETTING,
        account_type=AccountType.CASH,
        base_currency=None,
        starting_balances=[Money(100_000_000, USDT)],
    )
    for symbol, rows in data.items():
        instrument = _instrument(symbol, _decimals(rows))
        engine.add_instrument(instrument)
        bar_type = desks.bar_type(symbol, VENUE, "5m")
        frame = pd.DataFrame(
            [r[1:] for r in rows],
            columns=["open", "high", "low", "close", "volume"],
            index=pd.to_datetime([r[0] + STEP for r in rows], unit="s", utc=True),
        )
        engine.add_data(BarDataWrangler(bar_type, instrument).process(frame))
    built = desks.screener(VENUE, RULES)
    engine.add_actor(Screener(msgspec.structs.replace(built.config, warm_bars=0, feed="bars")))
    engine.add_actor(seats(sorted(data)))
    if not screened:
        for symbol in data:
            for strategy in desks.for_symbol(VENUE, symbol):
                engine.add_strategy(strategy)
    fired: list[dict] = []
    engine.kernel.msgbus.subscribe(topic=topics.SCREENED, handler=fired.append)
    engine.run()
    return engine, fired


def trades(engine) -> dict[tuple[str, str], list[tuple[int, int, str]]]:
    """(rule, symbol) -> [(entry candle open, exit candle open, reason)]; a fill at a close."""
    from nautilus_trader.model.enums import OrderSide

    rule_of = {f"Nfi{r[-2:].upper()}": r for r in RULES}
    out: dict = defaultdict(list)
    entry: dict = {}
    fills = sorted((o for o in engine.cache.orders() if o.filled_qty > 0), key=lambda o: o.ts_last)
    for order in fills:
        key = (rule_of[order.strategy_id.value.split("-")[0]], order.instrument_id.symbol.value)
        at = order.ts_last // 10**9 - STEP
        if order.side == OrderSide.BUY:
            entry[key] = at
            continue
        why = next((t.split("=", 1)[1] for t in order.tags or [] if t.startswith("why=")), "")
        out[key].append((entry.pop(key), at, why or "stop"))
    for key, at in entry.items():
        out[key].append((at, -1, "open"))
    return dict(out)


def fires(data: dict) -> set[tuple[str, str, int]]:
    """(rule, symbol, candle open) where a flat desk enters, by the frame folded directly."""
    out = set()
    for symbol, rows in data.items():
        frame = Frame()
        for row in rows:
            frame.update_raw(*row)
            if frame.fresh and frame.initialized:
                for rule, signals in SIGNALS.items():
                    if _nfi.enters(*signals(frame)):
                        out.add((rule, symbol, row[0]))
    return out


def unmatched(fired: set, traded: dict) -> list[str]:
    """Every entry must be on a fired bar, and every fired bar on a coin no desk held must be
    an entry of that rule. A coin held by any rule takes no second long: one bet per coin."""
    entries = {(rule, s, e) for (rule, s), ts in traded.items() for e, _, _ in ts}
    held = defaultdict(list)
    for (_, s), ts in traded.items():
        held[s] += [(e, x if x >= 0 else math.inf) for e, x, _ in ts]
    out = [f"entry without a fire: {e}" for e in sorted(entries - fired)]
    for rule, s, t in sorted(fired - entries):
        if not any(e <= t <= x for e, x in held[s]):
            out.append(f"fire on a flat coin with no entry: {(rule, s, t)}")
    return out


@pytest.fixture(scope="module")
def data():
    return candles()


@pytest.fixture(scope="module")
def arms(data):
    with pytest.MonkeyPatch.context() as mp:
        for name in [k for k in os.environ if k.startswith(("TRADING_", "TILL_"))]:
            mp.delenv(name, raising=False)
        mp.setenv("TRADING_VENUES", VENUE)
        mp.setenv("TRADING_STRATEGIES", " ".join(RULES))
        mp.setenv(f"TRADING_SCAN_{VENUE}", "1")
        mp.setenv("TRADING_SCAN_RULES", ",".join(RULES))
        mp.setenv("TRADING_SCAN_SCREEN", "1")
        mp.setenv("TRADING_DESKS_PER_CORE", "1000")
        always, fired_always = _run(data, screened=False)
        spawned, fired_spawned = _run(data, screened=True)
        return {
            "always": (trades(always), fired_always),
            "spawned": (trades(spawned), fired_spawned),
        }


def _fired_set(msgs: list[dict]) -> set[tuple[str, str, int]]:
    return {(m["rule"], m["instrument"], m["open"]) for m in msgs}


def test_the_screener_actor_fires_where_the_frame_folded_directly_does(data, arms):
    """The actor's dispatch - its bar type, its hold-back while cold, its one frame for three
    rules - adds nothing to the signal: the same bars folded by hand fire on the same candles."""
    _, fired = arms["always"]
    want = fires(data)
    assert {r for r, _, _ in want} == set(RULES), "every rule must fire for the parity to bite"
    assert _fired_set(fired) == want


def test_every_live_desk_entry_is_a_screener_fire_and_every_flat_fire_an_entry(data, arms):
    """Today's arrangement, a desk per rule and coin all along, against the screener: a desk
    entry the screener missed, or a fire on a flat coin the desk let pass, is drift."""
    traded, fired = arms["always"]
    assert sum(len(t) for t in traded.values()) >= 10
    assert unmatched(_fired_set(fired), traded) == []


def test_one_perturbed_candle_breaks_the_parity(data, arms):
    """The control: the same check against the screener fed one candle off by 5% on a bar it
    fired on. If this passed, the parity above would be a check that cannot fail."""
    traded, fired = arms["always"]
    _, symbol, t = sorted(_fired_set(fired))[0]
    bent = dict(data)
    bent[symbol] = [
        (o, a, h * 1.05, lo, c * 1.05, v) if o == t else (o, a, h, lo, c, v)
        for o, a, h, lo, c, v in data[symbol]
    ]
    assert unmatched(fires(bent), traded) != []


def test_a_spawned_desk_trades_what_an_always_on_desk_trades(arms):
    """Same entry candle, exit candle and reason for every rule and coin. A spawned desk that
    entered a bar late, missed the seeded bar, or exited off a frame it rebuilt moves one."""
    always, _ = arms["always"]
    spawned, fired = arms["spawned"]
    for rule in RULES:
        assert any(k[0] == rule for k in always), f"{rule} never traded: nothing compared"
    assert spawned == always
    assert unmatched(_fired_set(fired), spawned) == []


class Venue:
    """Klines as the exchange serves them: from `start`, 1,000 at most, the open one included.
    A `withheld` candle is missing from the first ask after it closed, as if not yet published."""

    def __init__(self, rows, withheld=()) -> None:
        self.rows, self.now, self.withheld = rows, 0.0, set(withheld)
        self.opens = [r[0] for r in rows]

    async def klines(self, fetch, raw, minutes, start):
        lo = bisect.bisect_left(self.opens, start)
        hi = min(bisect.bisect_right(self.opens, self.now), lo + 1000)
        out = self.rows[lo:hi]
        hidden = {r[0] for r in out if r[0] + STEP <= self.now} & self.withheld
        self.withheld -= hidden
        return [r for r in out if r[0] not in hidden]


def _rest(symbol: str, venue: Venue):
    from till_infinity.strategies.nfi._screener import Screener, ScreenerConfig

    screener = Screener(ScreenerConfig(venue=VENUE, kind="bybit"))
    screener.market = venue
    screener.http = object()
    screener.frames[symbol], screener.raw[symbol], screener.cold[symbol] = Frame(), symbol, []
    return screener


def test_the_rest_feed_fires_where_the_bars_fold_does_once_each_and_late_ones_on_a_re_read(data):
    """Prod's feed: history then one read per close, folding closed candles only. A read
    repeated inside the step fires nothing twice; a candle missing at the first read makes the
    pass late, and the re-read fires it. The direct fold of the same bars is the reference."""
    symbol = "XDCUSDT-SPOT"
    rows = data[symbol]
    want = {(r, t) for r, _, t in fires({symbol: rows}) if t > rows[2499][0]}
    late_open = min(t for _, t in want)
    venue = Venue(rows, withheld={late_open})
    screener = _rest(symbol, venue)
    venue.now = rows[2499][0] + STEP + 3
    screener.warm(symbol, venue.now)
    assert symbol not in screener.cold
    assert screener.frames[symbol].initialized
    late = []
    for row in rows[2500:]:
        venue.now = row[0] + STEP + 3
        if screener.close(venue.now):
            late.append(row[0])
            assert screener.close(venue.now) is False
        screener.close(venue.now)
    got = [(m["rule"], m["open"]) for m in screener.pending]
    assert late == [late_open]
    assert len(got) == len(set(got)), "a re-read fired a candle twice"
    assert set(got) == want


def test_the_hourly_summary_counts_what_the_screener_did_and_starts_over(data):
    """The screener is otherwise silent while it runs, so this line is the only sign it is
    evaluating. Each count is checked against the run: candles folded, a candle missing at the
    final read counted stale and folded on the next, fires per rule, desks spawned and coins
    still cold. The second summary reads zero: an hour's counts are not carried into the next."""
    symbol = "XDCUSDT-SPOT"
    rows = data[symbol]
    venue = Venue(rows, withheld={rows[2510][0]})
    screener = _rest(symbol, venue)
    venue.now = rows[2499][0] + STEP + 3
    screener.warm(symbol, venue.now)
    screener.frames["COLDUSDT-SPOT"], screener.cold["COLDUSDT-SPOT"] = Frame(), []
    screener.folded = 0
    for row in rows[2500:2520]:
        venue.now = row[0] + STEP + 3
        screener.close(venue.now)
    screener.note_spawned()
    by_rule = {rule: sum(m["rule"] == rule for m in screener.pending) for rule in RULES}
    fires = " · ".join(f"{rule} {n}" for rule, n in by_rule.items())
    assert screener.summary() == (
        f"screener {VENUE}: 2 coins (1 cold), 20 candles folded, 1 stale, fires {fires}, "
        "1 desk(s) spawned"
    )
    zero = " · ".join(f"{rule} 0" for rule in RULES)
    assert screener.summary() == (
        f"screener {VENUE}: 2 coins (1 cold), 0 candles folded, 0 stale, fires {zero}, "
        "0 desk(s) spawned"
    )


def _a_fired_candle(data) -> tuple[str, list, int, set]:
    """A coin, its rows, the index of a candle some rule fires on past the warm-up, and those
    fires as `(rule, open)`."""
    symbol = "XDCUSDT-SPOT"
    rows = data[symbol]
    by_open = defaultdict(set)
    for rule, _, t in fires({symbol: rows}):
        by_open[t].add((rule, t))
    k = next(i for i in range(2600, len(rows)) if rows[i][0] in by_open)
    return symbol, rows, k, by_open[rows[k][0]]


def test_a_candle_that_closed_during_the_warm_up_is_screened_when_the_coin_warms(data):
    """A restart re-warms each coin; the candle that closed while it was down or cold is still
    actionable until the next close, which screens only its own. Warmed a second after that
    candle closed, the coin fires on it."""
    symbol, rows, k, want = _a_fired_candle(data)
    venue = Venue(rows)
    screener = _rest(symbol, venue)
    venue.now = rows[k][0] + STEP + 1
    screener.warm(symbol, venue.now)
    assert {(m["rule"], m["open"]) for m in screener.pending} == want
    assert all(m["until"] > venue.now * 1_000_000_000 for m in screener.pending)


def test_the_control_a_candle_before_the_last_closed_one_is_not_screened(data):
    """Warmed one close later, the fired candle is no longer the newest: not fired."""
    symbol, rows, k, want = _a_fired_candle(data)
    venue = Venue(rows)
    screener = _rest(symbol, venue)
    venue.now = rows[k][0] + 2 * STEP + 1
    screener.warm(symbol, venue.now)
    assert not want & {(m["rule"], m["open"]) for m in screener.pending}


def test_a_restart_does_not_screen_the_same_candle_twice(data):
    """What was screened is kept for the next start; the same candle re-warmed fires nothing.
    The control is the same restart with nothing kept, which fires it again."""
    symbol, rows, k, want = _a_fired_candle(data)
    venue = Venue(rows)
    first = _rest(symbol, venue)
    venue.now = rows[k][0] + STEP + 1
    first.warm(symbol, venue.now)
    kept = first.changed()
    assert kept is not None
    assert first.changed() is None, "unchanged, nothing new to keep"
    again = _rest(symbol, venue)
    again.restore(kept)
    again.warm(symbol, venue.now + 30)
    assert again.pending == []
    control = _rest(symbol, venue)
    control.warm(symbol, venue.now + 30)
    assert {(m["rule"], m["open"]) for m in control.pending} == want
