"""What the desk did, read from the cache mirror the node writes.

The dashboard's source of truth: `trades()` for the closed positions, which
are the ones with a result to score, and `taken()` for everything opened in a
window, held or closed. **Here under
`node/api/` rather than in a package of its own**, because
`tests/test_api.py::test_the_dashboard_imports_no_adapter_and_no_node` holds
that nothing the web API imports is a route to a broker, and the API's own
package is the one place under `node/` it may read. So this file imports
`sqlite3` and `utils/db` and nothing else.

## Where the numbers come from

A trade is an entry order joined to the position it opened:

* `positions.realized_pnl` is the **profit**, which is the venue's own
  accounting rather than a figure a rule computed.
* `orders.tags` carries what the rule intended - `rule`, `side`, `risk_money`,
  `mode`, `why`, `stop_vol`, `level` - written by
  `strategies/_record.decision` as `key=value` strings in a JSON array.

Neither side alone is enough: the venue knows nothing of our sizing and the
rule knows nothing of the fill, so `realised / risk_money` - an R, the only
unit a rule can be judged in - needs both. `orders.position_id` is the key.

## What is absent, and why it is empty rather than wrong

A refused trade produces no order and no position, so the four mirror tables
have no row for it. `notes` is the channel that holds one - published by
`strategies/_record.refusal` and written by `CachePersister` - and `declines`
tallies it. An empty tally reads as "not recorded", where a fabricated one
would read as "none happened".

**An exit records nothing beyond the fill.** Only entry orders carry tags, and
`positions` has no reason column, so why a position closed is not here: the
broker's own deal reason code is the only thing that can tell "took its target"
from "was taken by a stop somebody else moved", and it reaches
`node/diagnostics.py` over the bus rather than this file.
"""

from __future__ import annotations

import json
import math
import sqlite3
import statistics
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from till_infinity.utils.db import DEFAULT_DB

#: Trades below this are reported but not compared - too few to tell two rates
#: apart. The figure `promotion.sample_for` uses at its lowest rung.
ENOUGH = 30


@dataclass(slots=True)
class Trade:
    """One position: what a rule intended, and what the venue recorded.

    `trades()` returns the closed ones, which are the only ones with a result
    to score. `taken()` returns both, because "what has this desk done lately"
    and "what is it still holding" are questions about a position that has not
    closed yet.
    """

    strategy: str
    feed: str
    side: str
    profit: float
    risk_money: float
    seconds: float
    opened: float
    position_id: str
    rule: str = ""
    mode: str = ""
    reason: str = ""
    stop_vol: float = 0.0
    level: float = 0.0
    #: Still held. A position with no result to score yet.
    open: bool = False
    #: The venue's own fill prices, so a trade can be drawn on a chart.
    #: `None` and never zero: zero on a price axis is a marker at the bottom
    #: of the chart rather than an absent one.
    entry_price: float | None = None
    exit_price: float | None = None

    @property
    def closed(self) -> float:
        """When the venue closed it. The open time while it is still open."""
        return self.opened + self.seconds

    @property
    def r(self) -> float:
        """Profit in units of the risk it was sized for.

        Zero when the entry carried no `risk_money` tag, which is what a rule
        sized by a flat `trade_size` produces: `_sizing.quantity_for` only
        computes a risk budget when `risk` is above zero, and six of the eight
        rules declare it at zero.
        """
        return self.profit / self.risk_money if self.risk_money > 0 else 0.0

    @property
    def won(self) -> bool:
        return self.profit > 0


@dataclass(slots=True)
class Totals:
    """A set of trades, counted."""

    n: int = 0
    won: int = 0
    profit: float = 0.0
    risk: float = 0.0
    by_rule: dict[str, int] = field(default_factory=dict)
    by_feed: dict[str, int] = field(default_factory=dict)
    #: The trades themselves, because a spread cannot be accumulated. `mean_r`
    #: and `median_seconds` are per-trade statistics and `se_r` needs every
    #: value, so the rows are kept rather than folded into running sums.
    rows: list[Trade] = field(default_factory=list)

    @property
    def win_rate(self) -> float:
        return self.won / self.n if self.n else 0.0

    @property
    def mean_r(self) -> float:
        """The mean of per-trade R. **Not the book's return** - see `r`."""
        return statistics.fmean(row.r for row in self.rows) if self.rows else 0.0

    @property
    def total_r(self) -> float:
        return sum(row.r for row in self.rows)

    @property
    def se_r(self) -> float | None:
        """Standard error of `mean_r`. `None` under two trades.

        **Not zero.** A mean without its standard error and its count is a
        number nobody can judge, and a zero there reads as a measured
        certainty - which is the opposite of what one trade means.
        """
        if len(self.rows) < 2:
            return None
        spread = statistics.stdev(row.r for row in self.rows) / math.sqrt(len(self.rows))
        return spread if math.isfinite(spread) else None

    @property
    def median_seconds(self) -> float:
        return statistics.median(row.seconds for row in self.rows) if self.rows else 0.0

    def verdict(self, against: float | None = None) -> str:
        """A sentence, or a refusal to give one.

        **The refusal is the point.** Under `ENOUGH` a rate misleads more than
        it informs, so the count itself is the honest output. `against` is the
        pooled win rate, carried beside every row because a rate with nothing
        to be compared against reads as a finding when it is a summary.
        """
        if not self.n:
            return "no closed trades"
        if not self.comparable:
            return f"{self.n} trades - too few to characterise (need {ENOUGH})"
        edge = f", {self.win_rate - against:+.1%} against the pooled rate" if against else ""
        return (
            f"{self.n} trades, {self.win_rate:.0%} won{edge}, "
            f"{self.mean_r:+.2f}R mean, {self.total_r:+.1f}R total"
        )

    @property
    def r(self) -> float:
        """Total profit over total risk, not the mean of per-trade R.

        The mean of ratios weights a trade sized at a tenth the risk equally
        with one sized at full, which is not what a book earns.
        """
        return self.profit / self.risk if self.risk > 0 else 0.0

    @property
    def comparable(self) -> bool:
        return self.n >= ENOUGH


def _tags(raw: str | None) -> dict[str, str]:
    """`["rule=bands", "side=+1"]` as a mapping. Unparseable reads as empty."""
    if not raw:
        return {}
    try:
        items = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(items, list):
        return {}
    out: dict[str, str] = {}
    for item in items:
        text = str(item)
        if "=" in text:
            key, _, value = text.partition("=")
            out[key] = value
    return out


def _number(tags: dict[str, str], name: str) -> float:
    try:
        return float(tags.get(name, 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _price(value: object) -> float | None:
    """A fill price, or `None` where the column holds nothing usable.

    Zero is `None` here: no instrument this desk trades is priced at zero, and
    a zero drawn on a price axis is a marker at the bottom of the chart rather
    than an absent one.
    """
    try:
        found = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return found if math.isfinite(found) and found != 0.0 else None


#: A position with the tags of the order that opened it.
#:
#: A `LEFT JOIN` so a position whose opening order the mirror never saw is
#: still counted - its profit is real whether or not the intent was recorded.
#: `avg_px_open` and `avg_px_close` rather than the order's `avg_px`, because a
#: position scaled into has one average and its first order has another.
_SELECT = """
SELECT p.position_id, p.instrument_id, p.strategy_id, p.side,
       p.realized_pnl, p.ts_opened, p.ts_closed, p.is_open,
       p.avg_px_open, p.avg_px_close, o.tags
  FROM positions AS p
  LEFT JOIN orders AS o ON o.client_order_id = p.opening_order_id
"""

#: Closed positions, newest first.
_CLOSED = _SELECT + " WHERE p.is_open = 0 ORDER BY p.ts_closed DESC LIMIT ?"

#: Everything opened since a moment, newest first, held or closed. `ts_opened`
#: and not `ts_closed` so an open position is in the window it was taken in,
#: and because `positions_strategy` is the index that covers it.
_TAKEN = _SELECT + " WHERE p.ts_opened >= ? ORDER BY p.ts_opened DESC LIMIT ?"


def read_only(path: Path | str = DEFAULT_DB) -> sqlite3.Connection:
    """A connection that cannot write, so a dashboard cannot corrupt the desk.

    `mode=ro` refuses to create the file too, so a wrong path is an error here
    rather than an empty database that reads as a desk which has done nothing.
    """
    return sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True)


def _trade(row: tuple) -> Trade:
    """One row of `_SELECT` as a `Trade`."""
    pid, feed, strategy, side, pnl, opened, closed, is_open, entry, exit_, raw = row
    tags = _tags(raw)
    held = bool(is_open)
    return Trade(
        strategy=str(strategy or ""),
        feed=str(feed or ""),
        side=str(side or ""),
        profit=float(pnl or 0.0),
        risk_money=_number(tags, "risk_money"),
        # Zero while it is open: `ts_closed` is unset there, and a duration
        # measured against it would be the whole age of the epoch.
        seconds=0.0 if held else max(0.0, (float(closed or 0) - float(opened or 0)) / 1e9),
        opened=float(opened or 0) / 1e9,
        position_id=str(pid or ""),
        rule=tags.get("rule", ""),
        mode=tags.get("mode", ""),
        reason=tags.get("why", ""),
        stop_vol=_number(tags, "stop_vol"),
        level=_number(tags, "level"),
        open=held,
        entry_price=_price(entry),
        exit_price=None if held else _price(exit_),
    )


def _read(sql: str, path: Path | str, args: tuple[object, ...]) -> list[Trade]:
    """Run one of the queries above. An unreadable file reads as no positions.

    Degrading rather than raising: a missing database is a panel with nothing
    in it, not a 500 on a dashboard somebody is using to see whether the desk
    is alive.
    """
    try:
        with read_only(path) as db:
            rows = db.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []
    return [_trade(row) for row in rows]


def trades(path: Path | str = DEFAULT_DB, *, limit: int = 100_000) -> list[Trade]:
    """Every closed trade, newest first."""
    return _read(_CLOSED, path, (int(limit),))


def taken(
    path: Path | str = DEFAULT_DB,
    *,
    since: float = 0.0,
    limit: int = 100_000,
) -> list[Trade]:
    """Every position opened at or after `since`, newest first, held or closed.

    `since` in unix seconds, as every other time in this module; the column is
    nanoseconds. Zero reads the lot.

    **The only view that can answer "has this desk done anything".** A closed
    trade is the unit a rule is judged in, but a desk that opened four
    positions an hour ago and has closed none is working, and `trades()` cannot
    say so.
    """
    return _read(_TAKEN, path, (int(max(0.0, since) * 1e9), int(limit)))


def totals(found: list[Trade]) -> Totals:
    """Count a set of trades. Pass the slice you want counted."""
    out = Totals(rows=list(found))
    for trade in found:
        out.n += 1
        out.won += 1 if trade.won else 0
        out.profit += trade.profit
        out.risk += trade.risk_money
        key = trade.rule or trade.strategy
        out.by_rule[key] = out.by_rule.get(key, 0) + 1
        out.by_feed[trade.feed] = out.by_feed.get(trade.feed, 0) + 1
    return out


def by_rule(found: list[Trade]) -> dict[str, Totals]:
    """One `Totals` per rule, so a book can be judged marginally."""
    return grouped(found, lambda trade: trade.rule or trade.strategy)


def grouped(found: list[Trade], key: Callable[[Trade], str]) -> dict[str, Totals]:
    """One `Totals` per label, by any label, sorted by name.

    The rule, the strategy class and the feed are different names for different
    things, and a rule that is quietly losing hides inside a strategy that is
    not - so the grouping key is the caller's, and every statistic is still
    `Totals`'.
    """
    groups: dict[str, list[Trade]] = {}
    for trade in found:
        groups.setdefault(key(trade), []).append(trade)
    return {name: totals(rows) for name, rows in sorted(groups.items())}


def declines(path: Path | str = DEFAULT_DB, *, limit: int = 100_000) -> dict[str, int]:
    """What the desk declined, by reason, commonest first.

    **The one question the four mirror tables cannot answer.** A gate that
    declines writes no order and no position, so a refusal exists only because
    a rule published it on `utils.topics.NOTES` and `CachePersister` wrote the
    row - see `strategies/_record.refusal`.

    Keyed on `context["why"]`, which is the rule's own short reason rather than
    its prose rationale, so the tally groups. A note with no `why` is counted
    under `unsaid` rather than dropped, because a refusal channel that silently
    discards malformed rows is the shape of a count nobody can trust.
    """
    file = Path(path)
    if not file.exists():
        return {}
    with read_only(file) as db:
        rows = db.execute(
            "SELECT COALESCE(NULLIF(json_extract(context, '$.why'), ''), 'unsaid'), COUNT(*)"
            " FROM notes WHERE kind = 'refusal'"
            " GROUP BY 1 ORDER BY 2 DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return {str(why): int(n) for why, n in rows}


def notes(
    path: Path | str = DEFAULT_DB,
    *,
    kind: str = "",
    limit: int = 1_000,
) -> list[dict[str, object]]:
    """Decisions that placed nothing, newest first. `kind` narrows them."""
    file = Path(path)
    if not file.exists():
        return []
    sql = "SELECT ts, actor, kind, title, rationale, context FROM notes"
    args: tuple[object, ...] = ()
    if kind:
        sql += " WHERE kind = ?"
        args = (kind,)
    sql += " ORDER BY ts DESC, id DESC LIMIT ?"
    with read_only(file) as db:
        rows = db.execute(sql, (*args, int(limit))).fetchall()
    found = []
    for ts, actor, note_kind, title, rationale, context in rows:
        try:
            parsed = json.loads(context or "{}")
        except (TypeError, ValueError):
            parsed = {}
        found.append(
            {
                "ts": int(ts or 0),
                "actor": str(actor or ""),
                "kind": str(note_kind or ""),
                "title": str(title or ""),
                "rationale": str(rationale or ""),
                "context": parsed,
            }
        )
    return found


def watermark(path: Path | str = DEFAULT_DB) -> int:
    """How many things the dashboard could show. 0 when there is no file.

    **A cache key for readers, and the reason it is not the file's mtime.** The
    API caches its reads against a stamp, on the argument that a record which
    has not changed cannot have a different answer in it. The mtime does not
    carry that argument: every order and account event bumps it without adding
    anything a view here reads, so a dashboard left open would re-read the
    whole table on each one, on a two-core box.

    Counts rather than a timestamp, because both tables only ever gain rows -
    so the sum rises when and only when there is something new to show.

    The one thing it does not catch is a closed position whose row is written
    again with a revised `realized_pnl`, since `add_position` replaces by id
    and the count does not move. That is the venue's final word on a trade
    already in the table, and a view one refresh behind on it is the price of
    not re-reading everything per account tick.
    """
    file = Path(path)
    if not file.exists():
        return 0
    with read_only(file) as db:
        closed = db.execute("SELECT COUNT(*) FROM positions WHERE is_open = 0").fetchone()[0]
        notes = db.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
    return int(closed) + int(notes)


def summary(path: Path | str = DEFAULT_DB) -> dict[str, object]:
    """One row for a status panel: how much is recorded and how recent."""
    try:
        with read_only(path) as db:
            orders, positions, closed, last = db.execute(
                "SELECT (SELECT COUNT(*) FROM orders),"
                "       (SELECT COUNT(*) FROM positions),"
                "       (SELECT COUNT(*) FROM positions WHERE is_open = 0),"
                "       (SELECT MAX(ts_closed) FROM positions)"
            ).fetchone()
    except sqlite3.Error:
        return {"orders": 0, "positions": 0, "closed": 0, "last_closed": 0.0}
    return {
        "orders": int(orders or 0),
        "positions": int(positions or 0),
        "closed": int(closed or 0),
        "last_closed": float(last or 0) / 1e9,
    }


__all__ = [
    "ENOUGH",
    "Totals",
    "Trade",
    "by_rule",
    "declines",
    "grouped",
    "notes",
    "read_only",
    "summary",
    "taken",
    "totals",
    "trades",
    "watermark",
]
