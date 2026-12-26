"""The desk's own SQL store for what the Nautilus cache holds.

**Shaped like `CacheDatabaseFacade` on purpose.** Nautilus documents that class
as "the base class for all cache databases" and it has 43 methods, but
`NautilusKernel` builds its backend from `config.cache.database.type`, accepts
only `"redis"`, raises on anything else, takes no instance to inject and leaves
`Cache` with no settable database. So in 1.231 a custom backend can be written
and cannot be installed. Naming these methods after the facade's - `add_order`,
`add_position`, `add_account`, `add` - means the day that changes, the facade
subclass is a delegation to this file rather than a rewrite of it.

Until then `CachePersister` drives it from the message bus, which records
everything and restores nothing: an actor starts after the engine has built
its cache, so `has_cache_backing` stays False.

**Columns, not blobs.** A key-value store of serialised events would persist
the same facts and answer no questions: `SELECT status, COUNT(*) FROM orders
GROUP BY status` is the reason this exists rather than a pickle per order. The
full event is kept beside the columns so nothing is lost to the schema's
opinion about what matters - which it was not, until measured: both writers
passed a literal `None` for `raw` while this paragraph claimed otherwise.

**The orders-to-positions join is the point of the `position_id` column.**
`risk_money` travels as a tag on the entry order and `realized_pnl` lives on
the position, so without a key between them `realised / risk_money` - an R,
the only unit a rule can be judged in - was not computable from this store.
Nautilus offers the key on both sides (`Order.position_id`,
`Position.opening_order_id`) and neither was stored.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from till_infinity.utils import db as shared_db

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    client_order_id TEXT PRIMARY KEY,
    venue_order_id  TEXT,
    instrument_id   TEXT NOT NULL,
    strategy_id     TEXT,
    side            TEXT,
    order_type      TEXT,
    quantity        REAL,
    filled_qty      REAL,
    avg_px          REAL,
    status          TEXT,
    tags            TEXT,
    position_id     TEXT,
    ts_init         INTEGER,
    ts_last         INTEGER,
    raw             TEXT
);
CREATE INDEX IF NOT EXISTS orders_instrument ON orders (instrument_id, ts_last);
CREATE INDEX IF NOT EXISTS orders_strategy ON orders (strategy_id, ts_last);
-- **The join between what a rule risked and what it made.** `risk_money` is a
-- tag on the entry order; `realized_pnl` is on the position. Without this the
-- two cannot be put together, so `realised / risk_money` - an R, the only unit
-- a rule can be judged in - was not computable from this store at all.
CREATE INDEX IF NOT EXISTS orders_position ON orders (position_id);

CREATE TABLE IF NOT EXISTS positions (
    position_id    TEXT PRIMARY KEY,
    instrument_id  TEXT NOT NULL,
    strategy_id    TEXT,
    side           TEXT,
    quantity       REAL,
    avg_px_open    REAL,
    avg_px_close   REAL,
    realized_pnl   REAL,
    is_open        INTEGER,
    opening_order_id TEXT,
    closing_order_id TEXT,
    ts_opened      INTEGER,
    ts_closed      INTEGER,
    raw            TEXT
);
CREATE INDEX IF NOT EXISTS positions_instrument ON positions (instrument_id, ts_opened);
CREATE INDEX IF NOT EXISTS positions_strategy ON positions (strategy_id, ts_opened);
CREATE INDEX IF NOT EXISTS positions_opening ON positions (opening_order_id);

CREATE TABLE IF NOT EXISTS accounts (
    account_id TEXT NOT NULL,
    ts_event   INTEGER NOT NULL,
    currency   TEXT,
    total      REAL,
    free       REAL,
    locked     REAL,
    raw        TEXT,
    PRIMARY KEY (account_id, ts_event, currency)
);

CREATE TABLE IF NOT EXISTS objects (
    key   TEXT PRIMARY KEY,
    kind  TEXT,
    ts    INTEGER,
    value BLOB
);
CREATE INDEX IF NOT EXISTS objects_kind ON objects (kind, ts);

-- **What the desk decided when it placed nothing.** The four tables above
-- mirror the cache, so each needs an order, a position or an account to exist.
-- A gate that declined a trade produces none of them, and what a desk declined
-- is often the thing worth knowing - a desk taking its own stops in profit for
-- twenty-one days was found by comparing intent against outcome, not by
-- reading either alone.
--
-- `context` is a JSON object so one of its keys can become a column through
-- `json_each` without this table learning what a caller wants to record.
CREATE TABLE IF NOT EXISTS notes (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        INTEGER NOT NULL,
    actor     TEXT NOT NULL,
    kind      TEXT NOT NULL,
    title     TEXT,
    rationale TEXT,
    context   TEXT
);
CREATE INDEX IF NOT EXISTS notes_kind ON notes (kind, ts);
CREATE INDEX IF NOT EXISTS notes_actor ON notes (actor, ts);
"""


def _f(value: Any) -> float | None:
    """A Nautilus `Price`/`Quantity`/`Money` as a float, or None."""
    if value is None:
        return None
    try:
        return float(value.as_double())
    except AttributeError:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None


def _s(value: Any) -> str | None:
    """An identifier or an enum as text.

    **`str()` on a Nautilus enum gives its integer**, because they are Cython
    ints: `str(OrderSide.BUY)` is `"1"`. A column of 1s and 2s is a column
    nobody can read and a `GROUP BY side` nobody can interpret, which is the
    whole point of storing columns. `.name` is what the enums carry and what
    `order_side_to_str` returns; identifiers have no `.name` and fall through
    to `str()` unchanged.
    """
    if value is None:
        return None
    return str(getattr(value, "name", value))


def _raw(obj: Any) -> str | None:
    """The whole event as JSON, or None if it will not serialise.

    **The docstring above promised this and the code passed a literal `None`**,
    so every `raw` column held nothing while the module claimed the full event
    was kept beside the columns. A schema's opinion about what matters is
    exactly what this is meant to survive, and the first thing it was needed
    for - an exit's reason, which is no column here - was not there.

    Returning None rather than raising keeps a persister failure from becoming
    a trading failure: this store records, and a record that cannot be written
    must not stop the order it describes.
    """
    try:
        return json.dumps(obj.to_dict(), default=str)
    except Exception:
        return None


class SqlCacheStore:
    """SQLite behind the facade's method names. One row per object, upserted."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # **Through `utils.db.connect` rather than `sqlite3` directly.** This
        # store used to open its own connection with `journal_mode=WAL` and
        # nothing else, which left it the one SQLite file here without a
        # `journal_size_limit` - the cap that file documents as the fix after a
        # 13.07 GB write-ahead log beside a 29.5 GB database took the desk out
        # for a day. It also gets `synchronous=NORMAL` and a busy timeout,
        # which is what the rest of the desk's stores already had.
        #
        # Handlers run on whichever thread published: a Nautilus timer fires on a
        # Rust thread, and a cancel or amend made there publishes its event there.
        # Python's sqlite3 does not serialise a shared connection, so two writes at
        # once fail with "bad parameter or other API misuse"; `_lock` serialises them.
        self.db = shared_db.connect(self.path)
        self._lock = threading.Lock()
        self.db.executescript(SCHEMA)
        self.db.commit()

    def _write(self, sql: str, *rows: tuple) -> None:
        with self._lock:
            for row in rows:
                self.db.execute(sql, row)
            self.db.commit()

    def close(self) -> None:
        with self._lock:
            self.db.commit()
            self.db.close()

    def add_order(self, order: Any) -> None:
        self._write(
            """INSERT INTO orders (client_order_id, venue_order_id, instrument_id,
                   strategy_id, side, order_type, quantity, filled_qty, avg_px,
                   status, tags, position_id, ts_init, ts_last, raw)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(client_order_id) DO UPDATE SET
                   venue_order_id=excluded.venue_order_id,
                   filled_qty=excluded.filled_qty, avg_px=excluded.avg_px,
                   status=excluded.status, ts_last=excluded.ts_last,
                   raw=excluded.raw""",
            (
                _s(order.client_order_id),
                _s(order.venue_order_id),
                _s(order.instrument_id),
                _s(order.strategy_id),
                _s(order.side),
                _s(order.order_type),
                _f(order.quantity),
                _f(order.filled_qty),
                _f(order.avg_px),
                _s(order.status),
                json.dumps(list(order.tags or ())),
                _s(getattr(order, "position_id", None)),
                order.ts_init,
                order.ts_last,
                _raw(order),
            ),
        )

    def add_position(self, position: Any) -> None:
        self._write(
            """INSERT INTO positions (position_id, instrument_id, strategy_id, side,
                   quantity, avg_px_open, avg_px_close, realized_pnl, is_open,
                   opening_order_id, closing_order_id, ts_opened, ts_closed, raw)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(position_id) DO UPDATE SET
                   quantity=excluded.quantity, avg_px_close=excluded.avg_px_close,
                   realized_pnl=excluded.realized_pnl, is_open=excluded.is_open,
                   ts_closed=excluded.ts_closed, raw=excluded.raw""",
            (
                _s(position.id),
                _s(position.instrument_id),
                _s(position.strategy_id),
                _s(position.side),
                _f(position.quantity),
                _f(position.avg_px_open),
                _f(position.avg_px_close),
                _f(position.realized_pnl),
                int(bool(position.is_open)),
                _s(getattr(position, "opening_order_id", None)),
                _s(getattr(position, "closing_order_id", None)),
                position.ts_opened,
                position.ts_closed,
                _raw(position),
            ),
        )

    def add_account(self, account: Any) -> None:
        """One row per currency per event, because an account is not one number.

        `base_currency=None` is normal on this desk - MT5 states tick values in
        the account currency and an exec client is built before it has
        connected - so the balances are read per currency rather than through
        `balance_total()` with no argument, which raises on exactly that case.
        """
        ts = getattr(account, "last_event", None)
        ts = getattr(ts, "ts_event", 0) if ts is not None else 0
        self._write(
            """INSERT OR REPLACE INTO accounts
                   (account_id, ts_event, currency, total, free, locked, raw)
               VALUES (?,?,?,?,?,?,?)""",
            *(
                (
                    _s(account.id),
                    ts,
                    _s(balance.currency),
                    _f(balance.total),
                    _f(balance.free),
                    _f(balance.locked),
                    None,
                )
                for balance in account.balances().values()
            ),
        )

    def add(self, key: str, value: bytes, kind: str = "", ts: int = 0) -> None:
        """The facade's general-object slot, given columns.

        `Cache.add(key, value)` is key-to-bytes, which persists a decision and
        answers nothing about it. `kind` and `ts` are this store's addition so
        the general objects stay queryable alongside the typed ones.
        """
        self._write(
            "INSERT OR REPLACE INTO objects (key, kind, ts, value) VALUES (?,?,?,?)",
            (key, kind, ts, value),
        )

    def add_note(
        self,
        *,
        ts: int,
        actor: str,
        kind: str,
        title: str = "",
        rationale: str = "",
        context: dict[str, Any] | None = None,
    ) -> None:
        """Record something that produced no order. Append-only."""
        self._write(
            "INSERT INTO notes (ts, actor, kind, title, rationale, context) VALUES (?,?,?,?,?,?)",
            (
                int(ts),
                str(actor),
                str(kind),
                str(title),
                str(rationale),
                json.dumps(context or {}, default=str),
            ),
        )

    def load(self, key: str) -> bytes | None:
        with self._lock:
            row = self.db.execute("SELECT value FROM objects WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def counts(self) -> dict[str, int]:
        """Row counts per table, for a health read and for the tests."""
        with self._lock:
            return {
                t: self.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("orders", "positions", "accounts", "objects")
            }
