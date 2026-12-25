"""Each venue's account, day, open positions and desks, read from the record.

Everything here comes from the cache mirror the node writes, so it covers every
venue the node trades. The MT5 file `book.py` reads covers one terminal only.
No account identifier is served: an account id is reduced to its venue.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from till_infinity.node.api import record

from . import data

#: Where `risk/day.py` keeps the guard's state. One key, whichever venue wrote it last.
GUARD_KEY = "risk.day"

#: Order states in which a stop is still working. `EMULATED` is held by the node.
WORKING = (
    "EMULATED",
    "RELEASED",
    "SUBMITTED",
    "ACCEPTED",
    "TRIGGERED",
    "PENDING_UPDATE",
    "PARTIALLY_FILLED",
)

#: The note kind `node/persistence/persister.record_start` writes; not imported, as
#: this package may import nothing else under `node/`.
START = "start"

#: The strategy id Nautilus gives a position no strategy of ours opened.
EXTERNAL = "EXTERNAL"

#: The window a desk counts as active in.
ACTIVE_HOURS = 24.0


@dataclass(frozen=True)
class Balance:
    currency: str
    total: float | None
    free: float | None
    locked: float | None


@dataclass(frozen=True)
class Day:
    """Today, UTC, against the daily loss limit."""

    date: str
    realised: float
    closed: int
    won: int
    currency: str
    #: The venue's cash at the start of the UTC day, the base the limit is a fraction of.
    opening: float | None
    #: `TRADING_DAILY_LOSS_FRACTION` as this service was given it; `None` when unset or zero.
    fraction: float | None
    limit: float | None
    #: Realised loss as a share of the limit; 1.0 or more is past it.
    used: float | None
    breached: bool


@dataclass(frozen=True)
class Held:
    """One open position, with the stop working against it if one is."""

    position_id: str
    venue: str
    instrument: str
    strategy: str
    rule: str
    side: str
    quantity: float | None
    entry: float | None
    stop: float | None
    #: `venue`, `emulated` (the node holds it and sends a market order) or empty.
    stop_held: str
    opened: float
    #: Not opened by a strategy of ours: adopted on reconciliation, or invented by the engine.
    external: bool


@dataclass(frozen=True)
class Desk:
    strategy: str
    taken: int
    refused: int
    last_seen: float | None
    open: int


@dataclass(frozen=True)
class VenueView:
    name: str
    balances: list[Balance]
    #: Unix seconds of the newest account row; `None` when the venue has none.
    as_of: float | None
    day: Day
    positions: list[Held]
    desks: list[Desk]
    #: `is_open` rows the node did not hold at its last start and has not touched since.
    stale: list[Held] = field(default_factory=list)


@dataclass(frozen=True)
class Guard:
    """The daily guard's persisted state. Node-wide: a halt stops opening on every venue."""

    present: bool
    date: str = ""
    current: bool = False
    realised: float | None = None
    opening: float | None = None
    halted: str = ""


@dataclass(frozen=True)
class Venues:
    now: float
    date: str
    venues: list[VenueView]
    guard: Guard
    active_hours: float
    message: str = ""
    configured: list[str] = field(default_factory=list)
    #: The node's last start, from the persister's note; `None` before the first one.
    started: float | None = None


def venue_of(name: str) -> str:
    """`BTCUSDT.BYBIT` and `BYBIT-001` both read `BYBIT`."""
    if "." in name:
        return name.rpartition(".")[2].upper()
    return name.partition("-")[0].upper()


def _num(value: object) -> float | None:
    try:
        found = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return found if math.isfinite(found) else None


def _fraction() -> float | None:
    raw = os.environ.get("TRADING_DAILY_LOSS_FRACTION", "").strip()
    found = _num(raw) if raw else None
    return found if found and found > 0 else None


def _configured() -> list[str]:
    raw = os.environ.get("TRADING_VENUES", "")
    return [name.strip().upper() for name in raw.split(",") if name.strip()]


def _midnight(now: float) -> float:
    day = dt.datetime.fromtimestamp(now, dt.UTC).date()
    return dt.datetime.combine(day, dt.time(), dt.UTC).timestamp()


def _accounts(db: sqlite3.Connection, start: float) -> dict[str, dict]:
    """Per venue: the latest balance per currency, and each currency's cash at `start`."""
    rows = db.execute(
        "SELECT account_id, currency, total, free, locked, ts_event FROM accounts a"
        " WHERE ts_event = (SELECT MAX(ts_event) FROM accounts b"
        "  WHERE b.account_id = a.account_id AND b.currency = a.currency)"
    ).fetchall()
    out: dict[str, dict] = {}
    for account, currency, total, free, locked, ts in rows:
        venue = venue_of(str(account or ""))
        held = out.setdefault(venue, {"balances": {}, "as_of": None, "opening": {}})
        held["balances"][str(currency or "")] = Balance(
            currency=str(currency or ""), total=_num(total), free=_num(free), locked=_num(locked)
        )
        when = float(ts or 0) / data.NANOS
        held["as_of"] = max(held["as_of"] or 0.0, when) or None

    cut = int(start * data.NANOS)
    openings = db.execute(
        "SELECT account_id, currency, total FROM accounts a WHERE ts_event = ("
        " SELECT COALESCE("
        "  (SELECT MAX(ts_event) FROM accounts b WHERE b.account_id = a.account_id"
        "    AND b.currency = a.currency AND b.ts_event < ?),"
        "  (SELECT MIN(ts_event) FROM accounts b WHERE b.account_id = a.account_id"
        "    AND b.currency = a.currency AND b.ts_event >= ?)))",
        (cut, cut),
    ).fetchall()
    for account, currency, total in openings:
        venue = venue_of(str(account or ""))
        held = out.setdefault(venue, {"balances": {}, "as_of": None, "opening": {}})
        held["opening"][str(currency or "")] = _num(total)
    return out


def _cash(balances: dict[str, Balance]) -> str:
    """The currency a venue's P&L is stated in: its quote cash, not a coin it holds."""
    for name in ("USD", "USDT", "USDC"):
        if name in balances:
            return name
    return next(iter(balances), "")


def _stops(db: sqlite3.Connection) -> list[tuple]:
    marks = ",".join("?" for _ in WORKING)
    return db.execute(
        "SELECT position_id, instrument_id, strategy_id, side,"
        " json_extract(raw, '$.trigger_price'), json_extract(raw, '$.emulation_trigger'), status"
        f" FROM orders WHERE status IN ({marks})"
        " AND (order_type LIKE '%STOP%')",
        WORKING,
    ).fetchall()


def _start(db: sqlite3.Connection) -> tuple[int | None, set[str]]:
    """The node's last start in ns, and the positions its cache held then."""
    row = db.execute(
        "SELECT ts, context FROM notes WHERE kind = ? ORDER BY ts DESC LIMIT 1", (START,)
    ).fetchone()
    if not row:
        return None, set()
    try:
        held = json.loads(row[1] or "{}").get("open") or []
    except (TypeError, ValueError, AttributeError):
        held = []
    return int(row[0] or 0), {str(pid) for pid in held}


def _open(db: sqlite3.Connection) -> tuple[list[Held], list[Held], float | None]:
    """Open rows split into current and stale, and the start that split them.

    A row is current if the cache held it at the last start or it changed since.
    Any other `is_open` row lost its close while the node was down, or predates
    the start note, and is not counted as open.
    """
    started, held = _start(db)
    rows = db.execute(
        "SELECT p.position_id, p.instrument_id, p.strategy_id, p.side, p.quantity,"
        " p.avg_px_open, p.ts_opened, o.tags,"
        " COALESCE(json_extract(p.raw, '$.ts_last'), p.ts_opened)"
        " FROM positions p LEFT JOIN orders o ON o.client_order_id = p.opening_order_id"
        " WHERE p.is_open = 1 ORDER BY p.ts_opened DESC"
    ).fetchall()
    stops = _stops(db)
    current: list[Held] = []
    stale: list[Held] = []
    for pid, instrument, strategy, side, quantity, entry, opened, tags, last in rows:
        mine = [s for s in stops if s[0] == pid] or [
            s for s in stops if s[1] == instrument and s[2] == strategy
        ]
        stop = mine[0] if mine else None
        emulated = stop is not None and (
            stop[6] == "EMULATED" or str(stop[5] or "NO_TRIGGER") != "NO_TRIGGER"
        )
        name = str(strategy or "")
        fresh = started is not None and (str(pid or "") in held or int(float(last or 0)) >= started)
        (current if fresh else stale).append(
            Held(
                position_id=str(pid or ""),
                venue=venue_of(str(instrument or "")),
                instrument=str(instrument or ""),
                strategy=name,
                rule=record._tags(tags).get("rule", ""),
                side=str(side or ""),
                quantity=_num(quantity),
                entry=_num(entry),
                stop=_num(stop[4]) if stop else None,
                stop_held=("emulated" if emulated else "venue") if stop else "",
                opened=float(opened or 0) / data.NANOS,
                external=name.upper() == EXTERNAL or name == "",
            )
        )
    return current, stale, (started / data.NANOS if started else None)


def _closed_today(db: sqlite3.Connection, start: float) -> dict[str, tuple[float, int, int]]:
    rows = db.execute(
        "SELECT instrument_id, realized_pnl FROM positions WHERE is_open = 0 AND ts_closed >= ?",
        (int(start * data.NANOS),),
    ).fetchall()
    out: dict[str, tuple[float, int, int]] = {}
    for instrument, pnl in rows:
        venue = venue_of(str(instrument or ""))
        profit = _num(pnl) or 0.0
        realised, closed, won = out.get(venue, (0.0, 0, 0))
        out[venue] = (realised + profit, closed + 1, won + (1 if profit > 0 else 0))
    return out


def _guard(db: sqlite3.Connection, today: str) -> Guard:
    row = db.execute("SELECT value FROM objects WHERE key = ?", (GUARD_KEY,)).fetchone()
    if not row or not row[0]:
        return Guard(present=False)
    try:
        kept = json.loads(row[0])
    except (TypeError, ValueError):
        return Guard(present=False)
    if not isinstance(kept, dict):
        return Guard(present=False)
    date = str(kept.get("day") or "")
    return Guard(
        present=True,
        date=date,
        current=date == today,
        realised=_num(kept.get("realised")),
        opening=_num(kept.get("opening_equity")),
        halted=str(kept.get("halted") or "") if date == today else "",
    )


def _day(date: str, closes: tuple[float, int, int], currency: str, opening: float | None) -> Day:
    realised, closed, won = closes
    fraction = _fraction()
    limit = fraction * opening if fraction and opening else None
    used = max(0.0, -realised) / limit if limit else None
    return Day(
        date=date,
        realised=realised,
        closed=closed,
        won=won,
        currency=currency,
        opening=opening,
        fraction=fraction,
        limit=limit,
        used=used,
        breached=bool(limit) and realised <= -(limit or 0.0),
    )


def _desks(where: Path, positions: list[Held], since: float) -> dict[str, list[Desk]]:
    """Strategies that took or were refused a trade since `since`, or hold one, by venue."""
    tally: dict[tuple[str, str], list[float]] = {}

    def note(strategy: str, instrument: str, taken: int, refused: int, at: float) -> None:
        venue = venue_of(instrument) if "." in instrument else ""
        if not venue and "_" in strategy:
            venue = strategy.rpartition("_")[2].upper()
        row = tally.setdefault((venue, strategy or "unknown"), [0, 0, 0.0])
        row[0] += taken
        row[1] += refused
        row[2] = max(row[2], at)

    for trade in record.taken(where, since=since, limit=data.LIMIT):
        note(trade.strategy, trade.feed, 1, 0, trade.opened)
    for found in data._refusals(where, since=since):
        context = found.get("context") or {}
        feed = str(context.get("feed") or "") if isinstance(context, dict) else ""
        note(str(found.get("actor") or ""), feed, 0, 1, data._when(found))

    holding: dict[tuple[str, str], int] = {}
    for held in positions:
        key = (held.venue, held.strategy)
        holding[key] = holding.get(key, 0) + 1
        tally.setdefault(key, [0, 0, 0.0])

    out: dict[str, list[Desk]] = {}
    for (venue, strategy), (taken, refused, last) in tally.items():
        out.setdefault(venue, []).append(
            Desk(
                strategy=strategy,
                taken=int(taken),
                refused=int(refused),
                last_seen=last or None,
                open=holding.get((venue, strategy), 0),
            )
        )
    return out


def venues(path: Path | str | None = None, *, now: float | None = None) -> Venues:
    """Every venue the record or `TRADING_VENUES` names, each with its account and day."""
    where = Path(path) if path is not None else data.record_path()
    at = time.time() if now is None else now
    start = _midnight(at)
    date = dt.datetime.fromtimestamp(at, dt.UTC).strftime("%Y-%m-%d")
    configured = _configured()
    if not where.exists():
        return Venues(
            now=at,
            date=date,
            venues=[],
            guard=Guard(present=False),
            active_hours=ACTIVE_HOURS,
            message=f"No record at {where.name}; nothing to read venues from.",
            configured=configured,
        )
    try:
        with record.read_only(where) as db:
            accounts = _accounts(db, start)
            positions, stale, started = _open(db)
            closes = _closed_today(db, start)
            guard = _guard(db, date)
    except sqlite3.Error as error:
        return Venues(
            now=at,
            date=date,
            venues=[],
            guard=Guard(present=False),
            active_hours=ACTIVE_HOURS,
            message=f"The record could not be read: {error}",
            configured=configured,
        )
    desks = _desks(where, positions, at - ACTIVE_HOURS * 3600)
    names = {*configured, *accounts, *closes, *(p.venue for p in positions), *desks} - {""}
    order = {name: index for index, name in enumerate(configured)}
    out: list[VenueView] = []
    for name in sorted(names, key=lambda n: (order.get(n, len(order)), n)):
        account = accounts.get(name, {"balances": {}, "as_of": None, "opening": {}})
        currency = _cash(account["balances"])
        out.append(
            VenueView(
                name=name,
                balances=sorted(account["balances"].values(), key=lambda b: b.currency),
                as_of=account["as_of"],
                day=_day(
                    date, closes.get(name, (0.0, 0, 0)), currency, account["opening"].get(currency)
                ),
                positions=[p for p in positions if p.venue == name],
                stale=[p for p in stale if p.venue == name],
                desks=sorted(desks.get(name, []), key=lambda d: d.strategy),
            )
        )
    return Venues(
        now=at,
        date=date,
        venues=out,
        guard=guard,
        active_hours=ACTIVE_HOURS,
        configured=configured,
        started=started,
    )
