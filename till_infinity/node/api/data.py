"""What the dashboard is allowed to know, read from the desk's own files.

**Nothing here recomputes a trade statistic.** `record.py` is the reader and
`record.Totals` is every count, rate, mean and verdict on the page; this module
selects, windows and shapes. A second implementation of what a trade is worth
is the bug class this repository has paid for most often.

**There is no pairing to rebuild.** A trade is one row of the cache mirror - an
entry order joined to the position it opened, on `orders.position_id` - so
`record.Trade` is already the whole trade, and the prices it is drawn at come
off the same row as the profit rather than out of a second read keyed on a
timestamp.

Read-only by construction: every sqlite connection here is opened `mode=ro`
(`record.read_only` for the mirror, the same four characters for the bar
store), the parquet catalogues are only queried, and the import graph reaches
no `adapters/` module and nothing under `node/` but `node/api/` - see
`main.py`.

## What the mirror cannot answer, and is therefore not here

**Why a position closed.** Only entry orders carry tags and `positions` has no
reason column, so the exit mix, the realised reward-to-risk and the
target-against-stop split have no source. The broker's own deal reason code is
the only record of them, and it arrives on `utils.topics.CLOSED_DEALS` into
`node/diagnostics.py`, which this service may not import.

**Where a refusal happened.** A refusal note carries the rule, the reason and
the feed, and no price - so refusals are counted here and never drawn.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import math
import os
import sqlite3
import time
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from till_infinity.node.api import record
from till_infinity.utils.db import DEFAULT_DB

#: Repository root, so a relative `TILL_JOURNAL_DB` resolves the same whether
#: uvicorn was started from here or from the repository root.
ROOT = Path(__file__).resolve().parents[2]

#: How many positions a read reaches for. A window narrows which of them are
#: *scored*, not how many are read: a position can be opened well outside the
#: window it closed in, and both tables are indexed, so the bound is here to
#: cap memory rather than to spare the disk.
LIMIT = 100_000

#: There is no read-through cache in this module, and that is the change.
#:
#: The thing one defended against was a 3.8GB unindexed table scanned per
#: request on a two-core box that also runs the desk -
#: `tis-research-jobs-starve-the-service` is a measured outage of that shape.
#: The mirror is indexed and `main._stamp` already caches every view against
#: `record.watermark`, so a second cache here would only add a second answer to
#: the question of how stale the page is.


#: Interval names the bar stores use, in seconds. Markers are snapped to the
#: bar they fall in, because a marker whose time is not a bar's time is drawn
#: at whichever bar the chart library picks and reads as the wrong candle.
SECONDS: dict[str, int] = {
    "1m": 60,
    "3m": 180,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "2h": 7200,
    "4h": 14400,
    "1d": 86400,
    "1w": 604800,
}

#: Nautilus bar specifications, as the catalogue spells them in a directory
#: name, against the interval names the rest of the desk uses.
SPECS: dict[str, str] = {
    "1-MINUTE": "1m",
    "5-MINUTE": "5m",
    "15-MINUTE": "15m",
    "30-MINUTE": "30m",
    "1-HOUR": "1h",
    "4-HOUR": "4h",
    "1-DAY": "1d",
}

NANOS = 1_000_000_000


def record_path() -> Path:
    """The desk's record to read. `TILL_JOURNAL_DB`, else the shared default.

    The variable keeps its name because it is what every deploy sets, and it
    has always named the one file the desk writes - which is now the Nautilus
    cache mirror in the same file, so the path did not move.
    """
    return _resolve(os.environ.get("TILL_JOURNAL_DB") or DEFAULT_DB)


def prices_path() -> Path:
    """The sqlite bar store. `TILL_PRICES_DB`, else the collector's own path."""
    return _resolve(os.environ.get("TILL_PRICES_DB") or ".data/prices/prices.db")


def catalogues() -> dict[str, Path]:
    """Nautilus parquet catalogues to chart from, by the name the UI shows.

    `CORPUS_DIR` is the variable `node.backtest.catalogue()` reads, and is
    repeated rather than imported: importing that module would pull the
    backtest engine into a read-only web service for the sake of one path.
    """
    home = Path.home() / "till-data"
    return {
        "mt5": _resolve(os.environ.get("TILL_MT5_CATALOG") or str(home / "mt5")),
        "catalog": _resolve(os.environ.get("CORPUS_DIR") or str(home / "catalog")),
    }


def _resolve(raw: str | Path) -> Path:
    path = Path(raw).expanduser()
    return path if path.is_absolute() else (ROOT / path)


# ------------------------------------------------------------------- shapes


@dataclass(frozen=True)
class Window:
    """The span asked for, and the span the trades in it actually cover."""

    since: float | None = None
    until: float | None = None
    days: int | None = None
    first: float | None = None
    last: float | None = None


@dataclass(frozen=True)
class GroupView:
    """One `record.Totals`, flattened. Every field is that class's property.

    `mean_r` is the mean of per-trade R and `total_r` their sum, which is what
    the page compares rules by. `Totals.r` - profit over risk, the figure a
    book actually earned - is deliberately not here: two R columns side by
    side is how a mean of ratios comes to be read as a return.
    """

    name: str
    count: int
    wins: int
    win_rate: float
    mean_r: float
    total_r: float
    profit: float
    median_seconds: float
    enough: bool
    verdict: str
    #: Standard error of `mean_r`. `None` under two trades, where there is no
    #: spread to estimate - never zero, which reads as a measured certainty.
    se_r: float | None = None


@dataclass(frozen=True)
class TradeView:
    """One closed trade: what it scored, and where it sat on a chart.

    Every field is one column of the mirror or one tag of the entry order. The
    prices are the venue's own averages and are `None` where it recorded none -
    never zero, which on a price axis is a point at the bottom of the chart
    rather than a missing one.
    """

    #: The venue's position id, which is the row's identity and the key the
    #: broker's own deal rows join on. Never an order id: order ids namespace
    #: on the last hyphen and distinct strategies have collided on them.
    key: str
    strategy: str
    #: The rule that decided, from the entry order's `rule` tag. Falls back to
    #: the strategy class, because a rule that is quietly losing hides inside a
    #: strategy that is not and a blank cell hides it from both.
    rule: str
    feed: str
    #: The instrument's bare symbol, which is what a bar catalogue names a feed
    #: by. The mirror names it `SYMBOL.VENUE` and this service may not import
    #: the node's venue map, so the chart matches on either - see `markers`.
    symbol: str
    side: str
    #: Which arm of the rule decided, from the `mode` tag - `reject`, `flip`.
    #: **Not paper against live**: nothing records which of those a trade was,
    #: so a filter on this is a filter on the rule's arm.
    mode: str
    profit: float
    risk_money: float
    r: float
    won: bool
    seconds: float
    #: The rule's own reason for the entry, from the `why` tag. The closest
    #: thing the record has to "why this trade".
    why: str
    opened: float
    closed: float
    entry_price: float | None = None
    exit_price: float | None = None
    #: The level or zone edge the entry was taken against, from the `level`
    #: tag. Two rules of eight write it.
    level_price: float | None = None
    stop_vol: float | None = None


@dataclass(frozen=True)
class EquityPoint:
    """Cumulative realised R and money after each closed trade, in close order."""

    index: int
    time: float
    r: float
    profit: float
    cumulative_r: float
    cumulative_profit: float


@dataclass(frozen=True)
class DeclineView:
    """One named refusal, and how many trades it declined.

    `gate` is the rule's own `why` - `unsized`, `no_room_to_rest`,
    `through_the_stop` - which is the name of the check that said no. A
    refusal with no reason on it is counted under `unsaid` rather than dropped:
    a tally that silently discards malformed rows is a count nobody can trust.
    """

    gate: str
    count: int
    share: float


@dataclass(frozen=True)
class Overview:
    """Everything the header, the curve and the breakdowns need, in one read."""

    window: Window
    overall: GroupView
    by_strategy: list[GroupView]
    by_feed: list[GroupView]
    #: The desk-level label, where one was recorded. Grouped separately from
    #: the strategy because they are different names for different things and
    #: a rule that is quietly losing hides inside a strategy that is not.
    by_rule: list[GroupView]
    declines: list[DeclineView]
    equity: list[EquityPoint]
    trades: list[TradeView]
    modes: list[str]
    strategies: list[str]
    feeds: list[str]
    enough: int
    measured: list[Measured] = field(default_factory=list)


@dataclass(frozen=True)
class Measured:
    """A research figure to put beside a live one, if the operator has any.

    Read from `TILL_MEASURED_JSON`, a file the operator writes: a map of
    strategy name to `{trades, win_rate, mean_r, se_r, hold_seconds}`. There is
    no such file by default and nothing in this repository produces one, so the
    column is blank rather than zero - a zero would read as "the backtest said
    nothing works", which is a different claim from "nobody has measured this".
    """

    strategy: str
    trades: int | None = None
    win_rate: float | None = None
    mean_r: float | None = None
    se_r: float | None = None
    hold_seconds: float | None = None
    source: str = ""


@dataclass(frozen=True)
class SeriesView:
    """One chartable (feed, interval), and what covers it."""

    feed: str
    interval: str
    source: str
    venue: str
    bars: int | None
    first: float | None
    last: float | None


@dataclass(frozen=True)
class BarView:
    """One candle. `time` is unix seconds, which is what the chart takes."""

    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class MarkerView:
    """An entry or an exit, snapped to the bar it falls in."""

    time: int
    price: float
    kind: str
    side: str
    strategy: str
    r: float
    label: str


@dataclass(frozen=True)
class LevelLine:
    """A level the desk actually traded at, from the entry's `level` tag.

    **A level's price is not its name** - the filter moves it whenever it
    learns something - so two prices a few ticks apart may be one level, and
    this does not pretend to know which. Nothing is added up per level for the
    same reason: these are lines to look at.
    """

    price: float
    label: str
    traded: int


@dataclass(frozen=True)
class Chart:
    feed: str
    interval: str
    source: str
    venue: str
    bars: list[BarView]
    markers: list[MarkerView]
    levels: list[LevelLine] = field(default_factory=list)
    message: str = ""


@dataclass(frozen=True)
class SourceState:
    """One file or directory the dashboard reads, and whether it is there."""

    name: str
    kind: str
    path: str
    present: bool
    detail: str = ""


@dataclass(frozen=True)
class Health:
    """What is readable on this machine, and how much the record holds.

    `counts` is `record.summary` - orders, positions, closed positions and the
    newest close - because an empty dashboard over a record holding ten
    thousand orders and no closed position is a different problem from an empty
    dashboard over a missing file, and the reader should not have to guess
    which.

    **Read on every call, because it is four counts off primary keys in one
    statement.** This is the endpoint the container healthcheck polls every 60
    seconds, so anything it asks has to be cheap enough to run on a loop beside
    the desk, on the desk's own disk - a `GROUP BY` over an unindexed table
    there once took the desk out.
    """

    sources: list[SourceState]
    counts: dict[str, Any] = field(default_factory=dict)
    trades: int = 0
    message: str = ""


@dataclass(frozen=True)
class Event:
    """One thing the desk did, as the activity feed shows it.

    `kind` is `taken`, `closed` or `refused`: a position opened, a position
    closed, or a trade declined. `gate` is set on a refusal only.
    """

    time: float
    kind: str
    strategy: str
    feed: str
    gate: str
    title: str
    why: str


@dataclass(frozen=True)
class Pulse:
    """What one strategy has been doing lately, and when it last did anything."""

    strategy: str
    taken: int
    refused: int
    last_seen: float | None
    feeds: list[str]
    gates: list[DeclineView]


@dataclass(frozen=True)
class Activity:
    """The desk right now, from the record.

    **Freshness is a field, not a vibe.** `age` is seconds since the newest
    thing the desk recorded, and the page says it out loud: four health signals
    once read green over a desk that could not trade, and a panel that looks
    live while the file underneath it stopped moving is the same failure.
    """

    hours: float
    now: float
    age: float | None
    taken: int
    refused: int
    strategies: list[Pulse]
    gates: list[DeclineView]
    recent: list[Event]


# ------------------------------------------------------------------ reading


def _finite(value: float | None) -> float | None:
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


#: What an unlabelled field is called on screen. A rule that wrote no `rule`
#: tag, or a position the mirror holds with no opening order, gets this rather
#: than a default that would make a breakdown wrong in a way nobody can see.
UNRECORDED = "unrecorded"


def _symbol(feed: str) -> str:
    """`XAUUSD.DERIV` as `xauusd`, which is what a bar catalogue calls a feed.

    The venue is dropped rather than translated: a feed's short name lives in
    the node's venue map and this service may not import it, so the chart
    matches on the symbol and says which venue's candles it drew - see
    `markers` and `series`.
    """
    return feed.partition(".")[0].lower()


def views(found: Sequence[record.Trade]) -> list[TradeView]:
    """`record.Trade` as the page reads it. One row in, one row out."""
    return [
        TradeView(
            key=trade.position_id,
            strategy=trade.strategy,
            rule=trade.rule or trade.strategy or UNRECORDED,
            feed=trade.feed,
            symbol=_symbol(trade.feed),
            side=trade.side,
            mode=trade.mode,
            profit=trade.profit,
            risk_money=trade.risk_money,
            r=trade.r,
            won=trade.won,
            seconds=trade.seconds,
            why=trade.reason,
            opened=trade.opened,
            closed=trade.closed,
            entry_price=trade.entry_price,
            exit_price=trade.exit_price,
            level_price=trade.level or None,
            stop_vol=trade.stop_vol or None,
        )
        for trade in found
    ]


def groups(
    found: Sequence[record.Trade],
) -> tuple[record.Totals, dict[str, record.Totals], dict[str, record.Totals]]:
    """The pooled row and the two breakdowns the header needs, in one pass.

    Every statistic is `record.Totals`', so the page and anything else that
    scores this record agree by construction rather than by review.
    """
    rows = list(found)
    return (
        record.totals(rows),
        record.grouped(rows, lambda trade: trade.strategy or UNRECORDED),
        record.grouped(rows, lambda trade: trade.feed or UNRECORDED),
    )


def _when(note: dict[str, Any]) -> float:
    """A note's timestamp in seconds. The column is nanoseconds."""
    return float(note.get("ts") or 0) / NANOS


def _why(note: dict[str, Any]) -> str:
    """The name of the check that declined, as `record.declines` keys it."""
    context = note.get("context")
    found = str((context or {}).get("why") or "") if isinstance(context, dict) else ""
    return found or "unsaid"


def declines(
    path: Path | str,
    *,
    since: float | None = None,
    until: float | None = None,
) -> dict[str, int]:
    """Refusals by the name of the check that declined.

    Delegates to `record.declines`, which counts the same `context["why"]` in
    SQL, whenever no window is asked for. A window counts it in Python because
    the tally cannot be grouped and windowed in one indexed read of `notes`.
    """
    if since is None and until is None:
        return record.declines(path, limit=LIMIT)
    counted: dict[str, int] = defaultdict(int)
    for note in record.notes(path, kind="refusal", limit=LIMIT):
        when = _when(note)
        if since is not None and when < since:
            continue
        if until is not None and when > until:
            continue
        counted[_why(note)] += 1
    return dict(counted)


def _group_view(name: str, group: record.Totals, against: float | None = None) -> GroupView:
    """One `record.Totals` under the name it was grouped by."""
    return GroupView(
        se_r=group.se_r,
        name=name,
        count=group.n,
        wins=group.won,
        win_rate=group.win_rate,
        mean_r=_finite(group.mean_r) or 0.0,
        total_r=_finite(group.total_r) or 0.0,
        profit=group.profit,
        median_seconds=group.median_seconds,
        enough=group.comparable,
        verdict=group.verdict(against),
    )


def _group_views(found: dict[str, record.Totals], against: float | None = None) -> list[GroupView]:
    return [_group_view(name, group, against) for name, group in found.items()]


def overview(
    path: Path | str | None = None,
    *,
    mode: str = "",
    strategy: str = "",
    feed: str = "",
    since: float | None = None,
    until: float | None = None,
    days: int | None = None,
) -> Overview:
    """Score the record over a window, and shape it for one page load."""
    where = Path(path) if path is not None else record_path()
    # Oldest first. `record.trades` reads newest first, which is the right
    # order for a bounded read and the wrong one for a curve.
    found = sorted(record.trades(where, limit=LIMIT), key=lambda trade: trade.opened)
    modes = sorted({trade.mode for trade in found if trade.mode})
    names = sorted({trade.strategy for trade in found if trade.strategy})
    feeds = sorted({trade.feed for trade in found if trade.feed})

    if mode:
        found = [trade for trade in found if trade.mode == mode]
    if strategy:
        found = [trade for trade in found if trade.strategy == strategy]
    if feed:
        found = [trade for trade in found if trade.feed == feed]
    if since is not None:
        found = [trade for trade in found if trade.opened >= since]
    if until is not None:
        found = [trade for trade in found if trade.opened <= until]

    overall, by_strategy, by_feed = groups(found)
    shown = views(found)
    by_rule = record.grouped(found, lambda t: t.rule or t.strategy or UNRECORDED)
    refused = declines(where, since=since, until=until)
    total = sum(refused.values())

    return Overview(
        window=Window(
            since=since,
            until=until,
            days=days,
            first=min((t.opened for t in found), default=None),
            last=max((t.opened for t in found), default=None),
        ),
        overall=_group_view("overall", overall),
        by_strategy=_group_views(by_strategy, overall.win_rate),
        by_feed=_group_views(by_feed, overall.win_rate),
        by_rule=_group_views(by_rule, overall.win_rate),
        declines=[
            DeclineView(gate=gate, count=count, share=count / total if total else 0.0)
            for gate, count in sorted(refused.items(), key=lambda pair: -pair[1])
        ],
        equity=_equity(shown),
        trades=shown,
        modes=modes,
        strategies=names,
        feeds=feeds,
        enough=record.ENOUGH,
        measured=measured(sorted(by_strategy)),
    )


def measured(names: Sequence[str]) -> list[Measured]:
    """Research figures for these strategies, if a file names any.

    Missing is the normal case and is reported as missing. A strategy the file
    does not mention gets a row of `None`s, so the panel can say "no measured
    figure" in the place a number would have gone.
    """
    raw = os.environ.get("TILL_MEASURED_JSON", "").strip()
    found: dict[str, Any] = {}
    source = ""
    if raw:
        path = _resolve(raw)
        if path.exists():
            try:
                loaded = json.loads(path.read_text())
            except (OSError, ValueError):
                loaded = None
            if isinstance(loaded, dict):
                found = loaded
                source = path.name

    def number(row: Any, key: str) -> float | None:
        if not isinstance(row, dict):
            return None
        value = row.get(key)
        return _finite(value) if isinstance(value, int | float) else None

    out: list[Measured] = []
    for name in names:
        row = found.get(name)
        count = number(row, "trades")
        out.append(
            Measured(
                strategy=name,
                trades=int(count) if count is not None else None,
                win_rate=number(row, "win_rate"),
                mean_r=number(row, "mean_r"),
                se_r=number(row, "se_r"),
                hold_seconds=number(row, "hold_seconds"),
                source=source,
            )
        )
    return out


def _equity(shown: Sequence[TradeView]) -> list[EquityPoint]:
    """Cumulative realised R and money, in close order.

    Ordered by close rather than by open, because a curve is what the account
    had realised at a moment and a trade contributes nothing until it closes.
    """
    ordered = sorted(shown, key=lambda t: t.closed)
    points: list[EquityPoint] = []
    running_r = 0.0
    running_profit = 0.0
    for index, trade in enumerate(ordered, start=1):
        running_r += trade.r
        running_profit += trade.profit
        points.append(
            EquityPoint(
                index=index,
                time=trade.closed,
                r=trade.r,
                profit=trade.profit,
                cumulative_r=running_r,
                cumulative_profit=running_profit,
            )
        )
    return points


# **There is no per-level ledger, and it is not a missing read.** Adding a
# level's trades up needs the level's *identity*, because the filter moves its
# price whenever it learns something - group by price and one level traded
# twice becomes two levels traded once. No rule writes an identity: the
# `level` tag `strategies/_record.decision` carries is the price. So the
# honest view is `_level_lines`, which draws the prices traded and adds up
# nothing. See `a-level-study-is-a-study-of-its-key`.


# --------------------------------------------------------------------- bars


def _catalogue_series(root: Path) -> list[tuple[str, str, str, float | None, float | None]]:
    """(feed, interval, venue, first, last) for each bar directory under `root`.

    Coverage comes off the parquet file names, which carry the span Nautilus
    wrote, so listing what is chartable does not open a single parquet file.
    """
    folder = root / "data" / "bar"
    if not folder.is_dir():
        return []
    out: list[tuple[str, str, str, float | None, float | None]] = []
    for entry in sorted(folder.iterdir()):
        if not entry.is_dir() or "-" not in entry.name:
            continue
        instrument, _, rest = entry.name.partition("-")
        symbol, _, venue = instrument.partition(".")
        spec = rest.removesuffix("-LAST-EXTERNAL")
        interval = SPECS.get(spec)
        if not interval or not symbol:
            continue
        stamps = [t for file in entry.glob("*.parquet") for t in _span(file.stem)]
        out.append(
            (
                symbol.lower(),
                interval,
                venue,
                min(stamps, default=None),
                max(stamps, default=None),
            )
        )
    return out


def _span(stem: str) -> list[float]:
    """Unix seconds parsed out of a Nautilus parquet file name.

    `2026-06-24T17-15-00-000000000Z_2026-08-26T07-30-00-000000000Z`: date and
    time are hyphen-separated, so this reads the digits positionally rather
    than handing a malformed name to `datetime`.
    """
    found: list[float] = []
    for half in stem.split("_"):
        digits = [part for part in half.replace("T", "-").rstrip("Z").split("-") if part.isdigit()]
        if len(digits) < 6:
            continue
        year, month, day, hour, minute, second = (int(part) for part in digits[:6])
        try:
            moment = dt.datetime(year, month, day, hour, minute, second, tzinfo=dt.UTC)
        except ValueError:
            continue
        found.append(moment.timestamp())
    return found


#: Filled on first use and never invalidated - see `_price_series`.
_CACHE: dict[str, list[SeriesView]] = {}


def _price_series() -> list[SeriesView]:
    """(feed, interval, venue) in the sqlite bar store, best-covered venue first.

    Cached for the life of the process: the store is a 300MB file written by a
    collector that is retired, so the grouping is a full scan of a table that
    does not change under us.
    """
    if "series" in _CACHE:
        return _CACHE["series"]
    path = prices_path()
    if not path.exists():
        return _CACHE.setdefault("series", [])
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
        rows = conn.execute(
            "SELECT feed, interval, venue, COUNT(*), MIN(ts), MAX(ts) FROM bars"
            " GROUP BY feed, interval, venue ORDER BY COUNT(*) DESC"
        ).fetchall()
    found = [
        SeriesView(
            feed=feed,
            interval=interval,
            source="prices",
            venue=venue,
            bars=count,
            first=float(first),
            last=float(last),
        )
        for feed, interval, venue, count, first, last in rows
    ]
    return _CACHE.setdefault("series", found)


def series() -> list[SeriesView]:
    """Every chartable (source, feed, interval), richest coverage first.

    One row per source and venue rather than a merged "gold at 5m", because
    the same instrument's recorded spread runs 0.17 to 3.30 bps across venues
    and a chart that does not say whose candles it is drawing is a chart about
    an unnamed venue.
    """
    out: list[SeriesView] = []
    for name, root in catalogues().items():
        for feed, interval, venue, first, last in _catalogue_series(root):
            out.append(
                SeriesView(
                    feed=feed,
                    interval=interval,
                    source=name,
                    venue=venue,
                    bars=None,
                    first=first,
                    last=last,
                )
            )
    best: dict[tuple[str, str], SeriesView] = {}
    for found in _price_series():
        best.setdefault((found.feed, found.interval), found)
    out.extend(best.values())
    out.sort(key=lambda s: (s.feed, SECONDS.get(s.interval, 0), s.source))
    return out


def _catalogue_bars(
    root: Path, feed: str, interval: str, start: float, end: float
) -> list[BarView]:
    from nautilus_trader.persistence.catalog import ParquetDataCatalog

    spec = next((k for k, v in SPECS.items() if v == interval), "")
    venue = next(
        (v for f, i, v, _, _ in _catalogue_series(root) if f == feed and i == interval),
        "",
    )
    if not spec or not venue:
        return []
    bar_type = f"{feed.upper()}.{venue}-{spec}-LAST-EXTERNAL"
    bars = ParquetDataCatalog(str(root)).bars(
        bar_types=[bar_type],
        start=int(start * NANOS),
        end=int(end * NANOS),
    )
    return [
        BarView(
            time=bar.ts_event // NANOS,
            open=float(bar.open),
            high=float(bar.high),
            low=float(bar.low),
            close=float(bar.close),
            volume=float(bar.volume),
        )
        for bar in bars
    ]


def _store_bars(feed: str, interval: str, venue: str, start: float, end: float) -> list[BarView]:
    path = prices_path()
    if not path.exists():
        return []
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
        rows = conn.execute(
            "SELECT ts, open, high, low, close, volume FROM bars"
            " WHERE feed = ? AND interval = ? AND venue = ? AND ts >= ? AND ts <= ?"
            " ORDER BY ts",
            (feed, interval, venue, int(start), int(end)),
        ).fetchall()
    return [
        BarView(
            time=int(ts),
            open=float(o),
            high=float(h),
            low=float(low),
            close=float(c),
            volume=float(v or 0.0),
        )
        for ts, o, h, low, c, v in rows
    ]


def markers(shown: Iterable[TradeView], feed: str, interval: str) -> list[MarkerView]:
    """Entries and exits for one feed, snapped to the bar they fall in.

    **Matched on the instrument id or on its bare symbol**, because the two
    records name a feed differently and neither is wrong: the mirror holds the
    Nautilus `SYMBOL.VENUE` and a bar catalogue's directory names carry the
    symbol alone. A strict comparison drew no markers at all.
    """
    step = SECONDS.get(interval, 900)
    want = feed.lower()
    out: list[MarkerView] = []
    for trade in shown:
        if want not in (trade.feed.lower(), trade.symbol):
            continue
        if trade.entry_price is not None:
            out.append(
                MarkerView(
                    time=int(trade.opened // step * step),
                    price=trade.entry_price,
                    kind="entry",
                    side=trade.side,
                    strategy=trade.strategy,
                    r=trade.r,
                    label=f"{trade.side} {trade.rule}".strip(),
                )
            )
        if trade.exit_price is not None:
            out.append(
                MarkerView(
                    time=int(trade.closed // step * step),
                    price=trade.exit_price,
                    kind="exit",
                    side=trade.side,
                    strategy=trade.strategy,
                    r=trade.r,
                    label=f"{trade.r:+.2f}R",
                )
            )
    out.sort(key=lambda m: m.time)
    return out


def chart(
    feed: str,
    interval: str,
    *,
    source: str = "",
    venue: str = "",
    start: float | None = None,
    end: float | None = None,
    shown: Sequence[TradeView] = (),
) -> Chart:
    """Candles for one feed, with the markers for the trades taken on it.

    With no window asked for, the window is **where the trades are**, padded
    by sixty bars either side, because a chart of the most recent candles on a
    feed whose trades are three months old shows no trades at all.

    Markers outside the candles are dropped and counted in `message` rather
    than left in. The catalogue's coverage and the record's are different
    spans - us100 bars stop eight days before the us100 trades - and a marker
    the chart cannot place is drawn against whichever candle is nearest, which
    reads as a trade that did not happen there.
    """
    choices = [s for s in series() if s.feed == feed and s.interval == interval]
    if source:
        choices = [s for s in choices if s.source == source]
    if venue:
        choices = [s for s in choices if s.venue == venue]
    if not choices:
        return Chart(
            feed=feed,
            interval=interval,
            source=source,
            venue=venue,
            bars=[],
            markers=[],
            message=f"no bars for {feed} at {interval} in any catalogue on this machine",
        )

    chosen = max(choices, key=lambda s: s.last or 0.0)
    step = SECONDS.get(interval, 900)
    found = markers(shown, feed, interval)
    if start is None and end is None and found:
        start = min(mark.time for mark in found) - 60 * step
        end = max(mark.time for mark in found) + 60 * step
    first = start if start is not None else (chosen.last or 0.0) - 400 * step
    final = end if end is not None else (chosen.last or 0.0) + step

    if chosen.source == "prices":
        bars = _store_bars(chosen.feed, chosen.interval, chosen.venue, first, final)
    else:
        root = catalogues()[chosen.source]
        bars = _catalogue_bars(root, chosen.feed, chosen.interval, first, final)

    note = ""
    if not bars:
        note = f"{chosen.source} holds {feed} at {interval}, but nothing in this window"
        found = []
    elif found:
        inside = [mark for mark in found if bars[0].time <= mark.time <= bars[-1].time]
        if len(inside) < len(found):
            note = (
                f"{len(found) - len(inside)} of {len(found)} markers fall outside the candles "
                f"{chosen.source} holds for {feed}"
            )
        found = inside

    return Chart(
        feed=chosen.feed,
        interval=chosen.interval,
        source=chosen.source,
        venue=chosen.venue,
        bars=bars,
        markers=found,
        levels=_level_lines(shown, feed, bars),
        message=note,
    )


# **A refusal is counted and never drawn.** A rule that declines publishes its
# rule, its reason, its side and its feed, and no price - see
# `strategies/_record.refusal` - so there is no price axis to place it on. A
# marker drawn at a guessed price reads as a decision taken somewhere it was
# not, which is worse than an absent marker. `/api/overview` and
# `/api/activity` are where refusals are reported.


def _level_lines(
    shown: Sequence[TradeView],
    feed: str,
    bars: Sequence[BarView],
) -> list[LevelLine]:
    """Levels this feed was traded at, inside the candles' range.

    Rounded to six significant figures before grouping, which is a display
    tolerance and not a claim that two prices are one level: the filter moves a
    level whenever it learns something, so grouping by price is a study of the
    key rather than of the level. Nothing is added up here - these are lines to
    look at, and the count says how many trades landed on each.
    """
    if not bars:
        return []
    low = min(bar.low for bar in bars)
    high = max(bar.high for bar in bars)
    want = feed.lower()
    traded: dict[float, int] = defaultdict(int)

    for trade in shown:
        if want in (trade.feed.lower(), trade.symbol) and trade.level_price is not None:
            traded[float(f"{trade.level_price:.6g}")] += 1

    return [
        LevelLine(price=price, label=f"{price:.6g}", traded=count)
        for price, count in sorted(traded.items())
        if low <= price <= high
    ]


# ----------------------------------------------------------------- activity


def _refusals(path: Path | str, *, since: float = 0.0) -> list[dict[str, Any]]:
    """Refusal notes since a moment, newest first.

    **The only record of a trade not taken.** Nautilus persists orders and
    fills, so a trade that was never placed leaves nothing in the four mirror
    tables; `strategies/_record.refusal` publishes it and `CachePersister`
    writes the row.
    """
    found = record.notes(path, kind="refusal", limit=LIMIT)
    return [note for note in found if _when(note) >= since]


def activity(path: Path | str | None = None, *, hours: float = 6.0) -> Activity:
    """What each rule has taken and been refused over a recent window.

    Reads the record and nothing else. The broker knows what filled; only this
    knows what was wanted and declined, and under which check - which is the
    question "why did nothing trade" actually asks.

    Positions are windowed on when they were **opened**, so a position still
    held is in the window it was taken in. A close inside the window of a
    position opened before it is reported as a close and not as a trade taken.
    """
    where = Path(path) if path is not None else record_path()
    now = time.time()
    if not where.exists():
        return Activity(
            hours=hours,
            now=now,
            age=None,
            taken=0,
            refused=0,
            strategies=[],
            gates=[],
            recent=[],
        )

    since = now - hours * 3600
    opened = record.taken(where, since=since, limit=LIMIT)
    declined = _refusals(where, since=since)

    newest = max(
        (
            *(trade.closed for trade in opened),
            *(_when(note) for note in declined),
        ),
        default=None,
    )
    # Age is measured against the newest thing in the whole record, not the
    # newest inside the window: an empty window over a live desk and an empty
    # window over a dead one look identical otherwise.
    if newest is None:
        latest = record.taken(where, limit=1)
        last_note = record.notes(where, kind="refusal", limit=1)
        newest = max(
            (*(trade.closed for trade in latest), *(_when(note) for note in last_note)),
            default=None,
        )

    taken: dict[str, int] = defaultdict(int)
    refused: dict[str, int] = defaultdict(int)
    feeds: dict[str, set[str]] = defaultdict(set)
    gates: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    seen: dict[str, float] = {}
    pooled: dict[str, int] = defaultdict(int)

    for trade in opened:
        name = trade.strategy or "unknown"
        taken[name] += 1
        seen[name] = max(seen.get(name, 0.0), trade.closed)
        if trade.feed:
            feeds[name].add(trade.feed)
    for note in declined:
        # The note's `actor` is the strategy id the rule publishes under -
        # a refusal has no position and so no `strategy_id` column to read.
        name = str(note.get("actor") or "") or "unknown"
        gate = _why(note)
        refused[name] += 1
        gates[name][gate] += 1
        pooled[gate] += 1
        seen[name] = max(seen.get(name, 0.0), _when(note))
        context = note.get("context")
        feed = str((context or {}).get("feed") or "") if isinstance(context, dict) else ""
        if feed:
            feeds[name].add(feed)

    names = sorted(set(taken) | set(refused), key=lambda n: -(taken[n] + refused[n]))
    total_refused = sum(pooled.values())
    return Activity(
        hours=hours,
        now=now,
        age=None if newest is None else max(0.0, now - newest),
        taken=sum(taken.values()),
        refused=total_refused,
        strategies=[
            Pulse(
                strategy=name,
                taken=taken[name],
                refused=refused[name],
                last_seen=seen.get(name),
                feeds=sorted(feeds[name]),
                gates=[
                    DeclineView(gate=gate, count=count, share=count / refused[name])
                    for gate, count in sorted(gates[name].items(), key=lambda pair: -pair[1])
                ],
            )
            for name in names
        ],
        gates=[
            DeclineView(
                gate=gate,
                count=count,
                share=count / total_refused if total_refused else 0.0,
            )
            for gate, count in sorted(pooled.items(), key=lambda pair: -pair[1])
        ],
        recent=_recent(opened, declined, since=since),
    )


def _recent(
    opened: Sequence[record.Trade],
    declined: Sequence[dict[str, Any]],
    *,
    since: float,
    limit: int = 120,
) -> list[Event]:
    """Positions taken, positions closed and refusals, interleaved, newest first.

    A close is its own event rather than a field on the trade that opened it,
    because the feed is read as a sequence of things that happened and a
    position held for a week happened twice.
    """
    rows: list[Event] = []
    for trade in opened:
        label = trade.rule or trade.strategy or UNRECORDED
        rows.append(
            Event(
                time=trade.opened,
                kind="taken",
                strategy=trade.strategy,
                feed=trade.feed,
                gate="",
                title=f"{label} {trade.side} {trade.feed}".strip(),
                why=trade.reason,
            )
        )
        if not trade.open and trade.closed >= since:
            rows.append(
                Event(
                    time=trade.closed,
                    kind="closed",
                    strategy=trade.strategy,
                    feed=trade.feed,
                    gate="",
                    title=f"closed {label} {trade.feed}".strip(),
                    why=f"{trade.r:+.2f}R" if trade.risk_money > 0 else "",
                )
            )
    for note in declined:
        context = note.get("context")
        found = context if isinstance(context, dict) else {}
        rows.append(
            Event(
                time=_when(note),
                kind="refused",
                strategy=str(note.get("actor") or ""),
                feed=str(found.get("feed") or ""),
                gate=_why(note),
                title=str(note.get("title") or ""),
                why=str(note.get("rationale") or ""),
            )
        )
    rows.sort(key=lambda event: -event.time)
    return rows[:limit]


# ------------------------------------------------------------------- health


def health() -> Health:
    """Which of the four sources this machine has, and how much is recorded."""
    db = record_path()
    sources = [
        SourceState(
            name="record",
            kind="sqlite",
            path=str(db),
            present=db.exists(),
            detail="orders, positions and refusals" if db.exists() else "missing",
        ),
        SourceState(
            name="prices",
            kind="sqlite",
            path=str(prices_path()),
            present=prices_path().exists(),
            detail="recorded bars, many venues per feed",
        ),
    ]
    for name, root in catalogues().items():
        found = _catalogue_series(root)
        sources.append(
            SourceState(
                name=name,
                kind="parquet",
                path=str(root),
                present=bool(found),
                detail=", ".join(sorted({f"{f} {i}" for f, i, _, _, _ in found})) or "no bar data",
            )
        )

    if not db.exists():
        return Health(
            sources=sources,
            message=f"No record at {db}. Set TILL_JOURNAL_DB to the file the desk writes.",
        )

    # **Four counts off the primary keys, and nothing that scans.** The
    # container healthcheck probes this every 60 seconds, on the box that runs
    # the desk and has two cores. A `GROUP BY` over an unindexed table here
    # once ran on that loop, timed out at 15s a probe, and left the query it
    # had abandoned still reading - so the rule for this endpoint is that
    # every read it makes is indexed, whatever the page would like to show.
    counts = record.summary(db)
    closed = int(counts.get("closed") or 0)  # type: ignore[arg-type]
    note = ""
    if not closed:
        orders = int(counts.get("orders") or 0)  # type: ignore[arg-type]
        positions = int(counts.get("positions") or 0)  # type: ignore[arg-type]
        note = (
            f"This record holds {orders} order(s) and {positions} position(s), none of them "
            "closed, so there are no trades to score. Set TILL_JOURNAL_DB to the file the "
            "desk writes."
        )
    return Health(sources=sources, counts=counts, trades=closed, message=note)
