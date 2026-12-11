"""Closed trades, read from the cache mirror the node writes.

The dashboard's source of truth for what the desk did. **Here under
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

`declines` is always empty. A refused trade produces no order and no position,
so the cache mirror has no row for it and cannot be made to have one; the
`passed_over` tally needs a channel of its own in `strategies/_record.py`.
Returning nothing is the honest answer - an empty decline count reads as "not
recorded", where a fabricated one would read as "none happened".

The turn-model comparison is absent for the same reason.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from till_infinity.utils.db import DEFAULT_DB

#: Trades below this are reported but not compared - too few to tell two rates
#: apart. The figure `promotion.sample_for` uses at its lowest rung.
ENOUGH = 30


@dataclass(slots=True)
class Trade:
    """One closed trade: what a rule intended, and what the venue recorded."""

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

    @property
    def win_rate(self) -> float:
        return self.won / self.n if self.n else 0.0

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


#: Closed positions, newest first, with the tags of the order that opened them.
#: A `LEFT JOIN` so a position whose opening order the mirror never saw is
#: still counted - its profit is real whether or not the intent was recorded.
_TRADES = """
SELECT p.position_id, p.instrument_id, p.strategy_id, p.side,
       p.realized_pnl, p.ts_opened, p.ts_closed, o.tags
  FROM positions AS p
  LEFT JOIN orders AS o ON o.client_order_id = p.opening_order_id
 WHERE p.is_open = 0
 ORDER BY p.ts_closed DESC
 LIMIT ?
"""


def read_only(path: Path | str = DEFAULT_DB) -> sqlite3.Connection:
    """A connection that cannot write, so a dashboard cannot corrupt the desk.

    `mode=ro` refuses to create the file too, so a wrong path is an error here
    rather than an empty database that reads as a desk which has done nothing.
    """
    return sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True)


def trades(path: Path | str = DEFAULT_DB, *, limit: int = 100_000) -> list[Trade]:
    """Every closed trade, newest first."""
    try:
        with read_only(path) as db:
            rows = db.execute(_TRADES, (int(limit),)).fetchall()
    except sqlite3.Error:
        return []

    out: list[Trade] = []
    for pid, feed, strategy, side, pnl, opened, closed, raw in rows:
        tags = _tags(raw)
        seconds = max(0.0, (float(closed or 0) - float(opened or 0)) / 1e9)
        out.append(
            Trade(
                strategy=str(strategy or ""),
                feed=str(feed or ""),
                side=str(side or ""),
                profit=float(pnl or 0.0),
                risk_money=_number(tags, "risk_money"),
                seconds=seconds,
                opened=float(opened or 0) / 1e9,
                position_id=str(pid or ""),
                rule=tags.get("rule", ""),
                mode=tags.get("mode", ""),
                reason=tags.get("why", ""),
                stop_vol=_number(tags, "stop_vol"),
                level=_number(tags, "level"),
            )
        )
    return out


def totals(found: list[Trade]) -> Totals:
    """Count a set of trades. Pass the slice you want counted."""
    out = Totals()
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
    groups: dict[str, list[Trade]] = {}
    for trade in found:
        groups.setdefault(trade.rule or trade.strategy, []).append(trade)
    return {name: totals(rows) for name, rows in sorted(groups.items())}


def declines(path: Path | str = DEFAULT_DB, *, limit: int = 100_000) -> dict[str, int]:
    """Always empty: a refusal writes no order, so this store has no row for it.

    Kept as a function because the dashboard asks, and an empty answer with a
    reason is better than a route that disappears. The arguments are accepted
    and unused so the signature does not change when a refusal channel exists.
    """
    del path, limit
    return {}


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
    "read_only",
    "summary",
    "totals",
    "trades",
]
