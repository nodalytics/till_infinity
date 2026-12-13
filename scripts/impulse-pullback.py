"""Both arms of the H4 impulse pullback, resolved on the 5-minute bars.

    ./.secrets/lab.sh run scripts/impulse-pullback.py FEEDS=EURUSD,GOLD

Arm A is a market entry, arm B a midpoint limit; `docs/impulse-pullback.md`.
"""

from __future__ import annotations

import os
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from math import sqrt
from pathlib import Path

from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.config import BacktestEngineConfig, LoggingConfig
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import AccountType, OmsType
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.objects import Money, Quantity
from nautilus_trader.persistence.catalog.parquet import ParquetDataCatalog

from till_infinity.node.data.backtest import where
from till_infinity.strategies.impulse_pullback import (
    MARKET,
    MIDPOINT,
    ImpulsePullback,
    ImpulsePullbackConfig,
)

#: The deep 5-minute store. Bars, quotes and instruments, 2018-10 to 2026-11.
CATALOGUE = Path(os.environ.get("CORPUS_DIR", Path.home() / "till_infinity/data/mt5-deep"))
VENUE = Venue("MT5")
SPEC = "5-MINUTE-LAST-EXTERNAL"
BALANCE = float(os.environ.get("BACKTEST_BALANCE", "1000000"))
LEVERAGE = Decimal(os.environ.get("BACKTEST_LEVERAGE", "30"))


@dataclass(frozen=True, slots=True)
class Feed:
    """One instrument, with the two numbers the study measured for it.

    `round_trip` is a quoted round trip **in price**, the pessimistic of two
    snapshots that disagree by 1.4x on EURUSD and 3.7x on gold. The stored
    spread column is in points and this desk has measured it unusable.
    """

    symbol: str
    stop_mult: float
    round_trip: float
    size: Decimal


FEEDS = (
    Feed("EUR/USD", 1.0, 0.00011, Decimal("10000")),
    Feed("GOLD", 2.0, 0.59, Decimal("1")),
    Feed("AUD/USD", 1.0, 0.00011, Decimal("10000")),
    Feed("GBP/USD", 1.0, 0.00011, Decimal("10000")),
)
#: The claim names the first two; the rest are breadth and not the claim.
CLAIMED = ("EUR/USD", "GOLD")

ASKED = [p.strip().upper() for p in os.environ.get("FEEDS", "").split(",") if p.strip()]
START = os.environ.get("START") or None
END = os.environ.get("END") or None


@dataclass(frozen=True, slots=True)
class Trade:
    """One closed position, in R of the stop the rule declared for it."""

    r: float
    cost: float
    year: int
    #: The fill and the declared stop distance, so a mirror residual can be
    #: attributed: a fill the two arms do not share is not a barrier tie.
    entry: float
    stop: float


@dataclass(frozen=True, slots=True)
class Arm:
    """One run's trades, its branch counts, and the legs the venue refused."""

    name: str
    trades: tuple[Trade, ...]
    counts: dict[str, int]
    #: Orders the venue denied or rejected. **Must be zero.** Hand-submitted
    #: reduce-only exits were refused on 217 of 302 positions in an earlier
    #: study, leaving most trades a target and no stop at a spurious +0.44 R.
    refused: int
    entries: int
    why: Counter[str]

    @property
    def n(self) -> int:
        return len(self.trades)

    @property
    def mean(self) -> float:
        return sum(t.r for t in self.trades) / self.n if self.n else 0.0

    @property
    def t(self) -> float:
        """Mean over its own standard error. Zero below two trades."""
        if self.n < 2:
            return 0.0
        spread = sqrt(sum((t.r - self.mean) ** 2 for t in self.trades) / (self.n - 1))
        return self.mean / (spread / sqrt(self.n)) if spread > 0.0 else 0.0

    @property
    def win(self) -> float:
        return 100.0 * sum(1 for t in self.trades if t.r > 0.0) / self.n if self.n else 0.0

    @property
    def cost(self) -> float:
        return sum(t.cost for t in self.trades) / self.n if self.n else 0.0

    @property
    def years(self) -> str:
        """Years whose mean R is positive, over years with any trade at all."""
        by_year: dict[int, list[float]] = defaultdict(list)
        for trade in self.trades:
            by_year[trade.year].append(trade.r)
        good = sum(1 for rs in by_year.values() if sum(rs) > 0.0)
        return f"{good}/{len(by_year)}"

    def row(self) -> str:
        return (
            f"| {self.name} | {self.n} | {self.mean:+.4f} | {self.t:+.2f} | {self.win:.1f} "
            f"| {self.cost:.4f} | {self.mean - self.cost:+.4f} | {self.years} "
            f"| {self.entries} | {self.refused} |"
        )


def catalogue() -> ParquetDataCatalog:
    if not CATALOGUE.exists():
        raise SystemExit(f"no catalogue at {CATALOGUE}; set CORPUS_DIR")
    return ParquetDataCatalog(str(CATALOGUE))


def load(store: ParquetDataCatalog, feed: Feed):
    """One feed's instrument and its whole 5-minute series.

    Loaded once and reused across arms: the arms differ only in the strategy
    config, so re-reading 600,000 bars four times is the run's whole cost.
    """
    instrument_id = f"{feed.symbol}.{VENUE}"
    found = store.instruments(instrument_ids=[instrument_id])
    if not found:
        raise SystemExit(f"{instrument_id} is not in {CATALOGUE}")
    bars = store.bars(
        bar_types=[f"{instrument_id}-{SPEC}"], start=START, end=END, instrument_ids=None
    )
    if not bars:
        raise SystemExit(f"no {SPEC} bars for {instrument_id}")
    volume = Quantity(DEEP, found[0].size_precision)
    return found[0], [_tradable(bar, volume) for bar in bars]


#: Every bar's volume, replacing the feed's own. **Not a cosmetic change.**
#: Nautilus caps a limit order's fill at the bar's volume, and this feed's
#: volume column is a count of quotes rather than size - non-zero on all
#: 294,499 bars, and as low as 8. Left alone it partially fills a resting
#: limit, stranding a position below the venue's minimum trade size.
DEEP = 1_000_000_000


def _tradable(bar: Bar, volume: Quantity) -> Bar:
    """The same bar with a size the fill model cannot run out of.

    The volume carries the instrument's own size precision: the matching
    engine refuses a bar whose volume precision differs from it, and gold
    is 2 where the currency pairs are 0.
    """
    return Bar(
        bar_type=bar.bar_type,
        open=bar.open,
        high=bar.high,
        low=bar.low,
        close=bar.close,
        volume=volume,
        ts_event=bar.ts_event,
        ts_init=bar.ts_init,
    )


def _tagged(order, key: str) -> float | None:
    for tag in order.tags or ():
        if str(tag).startswith(f"{key}="):
            return float(str(tag).split("=", 1)[1])
    return None


def harvest(
    engine: BacktestEngine, instrument, round_trip: float, final_ns: int
) -> tuple[tuple[Trade, ...], int]:
    """Every closed position as an R, before cost, with its cost beside it.

    **Gross, because the mirror check is an accounting check.** Commission is
    charged to both sides, so leaving it in puts twice one round trip into
    `real + mirror` and reads as a side the measurement carries.
    """
    multiplier = float(instrument.multiplier)
    out: list[Trade] = []
    stranded = 0
    for position in engine.cache.positions():
        if not position.is_closed:
            continue
        if position.ts_closed >= final_ns:
            # `on_stop` flattens whatever is open at the last bar, so a
            # position the rule never closed reads as a trade years long.
            # Not a duration test: 30 H4 candles span two weekends in
            # wall-clock, which dropped 47 of 560 sound gold trades.
            stranded += 1
            continue
        opener = engine.cache.order(position.opening_order_id)
        stop = _tagged(opener, "stop_price") if opener is not None else None
        if not stop or stop <= 0.0:
            continue
        risk = float(position.peak_qty) * stop * multiplier
        if risk <= 0.0:
            continue
        gross = position.realized_pnl.as_double() + sum(
            c.as_double() for c in position.commissions()
        )
        out.append(
            Trade(
                r=gross / risk,
                cost=round_trip / stop,
                year=datetime.fromtimestamp(position.ts_opened / 1e9, UTC).year,
                entry=position.avg_px_open,
                stop=stop,
            )
        )
    return tuple(out), stranded


def run(feed: Feed, instrument, bars, name: str, **levers) -> Arm:
    """One engine over one feed, with one set of levers."""
    engine = BacktestEngine(
        config=BacktestEngineConfig(
            trader_id="PULLBACK-001",
            logging=LoggingConfig(log_level=os.environ.get("LOG_LEVEL", "ERROR")),
        )
    )
    engine.add_venue(
        venue=VENUE,
        oms_type=OmsType.HEDGING,
        account_type=AccountType.MARGIN,
        base_currency=USD,
        starting_balances=[Money(BALANCE, USD)],
        bar_execution=True,
        default_leverage=LEVERAGE,
    )
    engine.add_instrument(instrument)
    engine.add_data(bars)
    strategy = ImpulsePullback(
        config=ImpulsePullbackConfig(
            instrument_id=instrument.id,
            bar_type=BarType.from_str(f"{instrument.id}-{SPEC}"),
            trade_size=feed.size,
            stop_mult=feed.stop_mult,
            # Flat size and no risk fraction: an equity-scaled size makes R a
            # compounded number and the study's R is unweighted.
            risk=0.0,
            **levers,
        )
    )
    engine.add_strategy(strategy)
    engine.run()
    trades, stranded = harvest(engine, instrument, feed.round_trip, int(bars[-1].ts_event))
    counts = dict(strategy.counts) | {"stranded_trades": stranded}
    orders = engine.cache.orders()
    denied = [o for o in orders if o.status.name in ("DENIED", "REJECTED")]
    why = Counter(
        f"{o.order_type.name} {o.side.name} {o.status.name}: "
        f"{getattr(o.last_event, 'reason', 'no reason given')}"
        for o in denied
    )
    refused = len(denied)
    entries = len(orders)
    # Counts come off the cache, and `dispose()` empties it while keeping the
    # P&L - so a caller reading them after disposing concludes nothing traded.
    engine.dispose()
    return Arm(name, trades, counts, refused, entries, why)


def ties(real: Arm, mirror: Arm) -> str:
    """How much of `real + mirror` is trades that did not cancel, and how many.

    Both arms take the same fills, so a pair that does not sum to zero is one
    5-minute bar holding both barriers: the engine walks it in one order for
    either side, so the long and the short cannot both lose the race.
    """
    if real.n != mirror.n or not real.n:
        return " - unpaired, so the residual is not attributable"
    pairs = list(zip(real.trades, mirror.trades, strict=True))
    slipped = [(a, b) for a, b in pairs if abs(a.entry - b.entry) > 1e-12]
    shared = [a.r + b.r for a, b in pairs if abs(a.entry - b.entry) <= 1e-12]
    tied = [r for r in shared if abs(r) > 1e-9]
    out = [f"\n  {len(pairs)} pairs"]
    if slipped:
        drift = sum(abs(a.entry - b.entry) / a.stop for a, b in slipped) / len(slipped)
        out.append(f"{len(slipped)} filled at different prices, mean {drift:.4f} R apart")
    if tied:
        out.append(
            f"{len(tied)} of {len(shared)} shared fills did not cancel, "
            f"worst {max(tied, key=abs):+.3f} R"
        )
    elif shared:
        out.append(f"all {len(shared)} shared fills cancelled exactly")
    return "; ".join(out)


def report(feed: Feed, arms: list[Arm]) -> None:
    print(f"\n## {feed.symbol}  stop {feed.stop_mult:g} ATR, round trip {feed.round_trip:g}\n")
    print("| arm | n | R | t | win% | cost R | net R | years + | orders | refused |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for arm in arms:
        print(arm.row())
    named = {arm.name: arm for arm in arms}
    for base in (MARKET, MIDPOINT):
        pair = named.get(base), named.get(f"{base} mirror")
        if all(pair):
            real, mirror = pair
            print(
                f"\n`{base}` real + mirror: **{real.mean + mirror.mean:+.4f}** "
                f"(n {real.n} and {mirror.n}){ties(real, mirror)}"
            )
    for arm in arms:
        print(f"\n`{arm.name}` branches: {arm.counts}")
        for reason, count in arm.why.most_common():
            print(f"  refused x{count}: {reason}")


def main() -> None:
    print(f"host {where()}, catalogue {CATALOGUE}")
    store = catalogue()
    for feed in FEEDS:
        if ASKED and feed.symbol.replace("/", "") not in ASKED:
            continue
        instrument, bars = load(store, feed)
        span = (bars[0].ts_event / 1e9, bars[-1].ts_event / 1e9)
        print(
            f"\n{feed.symbol}: {len(bars)} bars, "
            f"{datetime.fromtimestamp(span[0], UTC):%Y-%m-%d} to "
            f"{datetime.fromtimestamp(span[1], UTC):%Y-%m-%d}, "
            f"multiplier {instrument.multiplier}"
        )
        arms = [
            run(feed, instrument, bars, MARKET, entry=MARKET),
            run(feed, instrument, bars, MIDPOINT, entry=MIDPOINT),
        ]
        if feed.symbol in CLAIMED:
            arms += [
                run(feed, instrument, bars, f"{MARKET} mirror", entry=MARKET, mirror=True),
                run(feed, instrument, bars, f"{MIDPOINT} mirror", entry=MIDPOINT, mirror=True),
                run(feed, instrument, bars, f"{MARKET} serial", entry=MARKET, serial=True),
                run(feed, instrument, bars, f"{MIDPOINT} serial", entry=MIDPOINT, serial=True),
            ]
        report(feed, arms)


if __name__ == "__main__":
    main()
