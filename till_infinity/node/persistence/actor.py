"""Record what the cache holds, because the kernel will not take a backend.

Nautilus documents `CacheDatabaseFacade` as "the base class for all cache
databases", and `NautilusKernel` then builds its backend from
`config.cache.database.type`, accepts only `"redis"`, raises on anything else,
exposes no parameter to inject an instance and leaves `Cache` with no settable
database. So the interface for a SQL backend exists and the selection does
not.

**This actor is the way round that, and it is strictly weaker in one respect
that matters.** It records everything and restores nothing: an actor starts
after the engine has built its cache, so `has_cache_backing` stays False and a
restart still comes up empty. Only a facade the kernel accepts can repopulate
the cache. When Nautilus opens that door, `SqlCacheStore` is already shaped for
it and this file is what gets deleted.

**It reads the cache rather than the event.** An event says what changed; the
cache says what the object now is, which is what a backend persists. So a fill
leads to `cache.order(id)` and the whole order is written, not the fill's own
fields - which also means a field added to `Order` upstream arrives here
without a change.
"""

from __future__ import annotations

from typing import Any

from nautilus_trader.common.actor import Actor
from nautilus_trader.common.config import ActorConfig

from till_infinity.utils import db as shared_db
from till_infinity.utils import topics

from .store import SqlCacheStore

#: Every order event, every position event, every account event, node-wide.
#: `events.order.*` and `events.position.*` are what the execution engine
#: publishes on; the account topic is per account id, so it is subscribed with
#: the same wildcard rather than per venue.
ORDERS = "events.order.*"
POSITIONS = "events.position.*"
ACCOUNTS = "events.account.*"

#: Where a decision that placed nothing is published. The engine's own topics
#: are above; this one is ours, and the constant lives in `utils/topics.py`
#: because a rule that declines a trade may not import this package.
NOTES = topics.NOTES


class PersisterConfig(ActorConfig, frozen=True):
    """Where to write. Nothing else is configurable on purpose."""

    #: The desk's shared SQLite file. One file, one WAL, one checkpointer -
    #: see `utils.db.DEFAULT_DB`. The journal writes `entries` here and this
    #: store writes `orders`, `positions`, `accounts` and `objects`.
    path: str = shared_db.DEFAULT_DB


class CachePersister(Actor):
    """Write orders, positions and accounts to SQL as the cache learns them."""

    def __init__(self, config: PersisterConfig) -> None:
        super().__init__(config)
        self._path = config.path
        self._store: SqlCacheStore | None = None
        #: Counted rather than inferred from row counts, because an upsert of
        #: an order already written leaves the table the same size and the
        #: question "is this thing running" needs an answer that moves.
        self.writes = {"orders": 0, "positions": 0, "accounts": 0, "failed": 0}

    def on_start(self) -> None:
        self._store = SqlCacheStore(self._path)
        self.msgbus.subscribe(topic=ORDERS, handler=self._on_order_event)
        self.msgbus.subscribe(topic=POSITIONS, handler=self._on_position_event)
        self.msgbus.subscribe(topic=ACCOUNTS, handler=self._on_account_event)
        self.msgbus.subscribe(topic=NOTES, handler=self._on_note)
        self.log.info(f"persisting the cache to {self._path}")

    def on_stop(self) -> None:
        for topic, handler in (
            (ORDERS, self._on_order_event),
            (POSITIONS, self._on_position_event),
            (ACCOUNTS, self._on_account_event),
            (NOTES, self._on_note),
        ):
            self.msgbus.unsubscribe(topic=topic, handler=handler)
        if self._store is not None:
            self._store.close()
            self._store = None
        self.log.info(f"persisted {self.writes}")

    def _on_order_event(self, event: Any) -> None:
        order = self.cache.order(getattr(event, "client_order_id", None))
        self._write("orders", order, self._add_order)

    def _on_position_event(self, event: Any) -> None:
        position = self.cache.position(getattr(event, "position_id", None))
        self._write("positions", position, self._add_position)

    def _on_account_event(self, event: Any) -> None:
        account = self.cache.account(getattr(event, "account_id", None))
        self._write("accounts", account, self._add_account)

    def _on_note(self, note: Any) -> None:
        """A decision that placed nothing. The payload is the note itself.

        Unlike the three above there is no cache to look it up in: nothing in
        the engine holds a refusal, so the mapping carried on the bus is all
        there is.
        """
        self._write("notes", note, self._add_note)

    def _add_note(self, note: Any) -> None:
        assert self._store is not None
        self._store.add_note(
            ts=int(note.get("ts", 0) or self.clock.timestamp_ns()),
            actor=str(note.get("actor", "")),
            kind=str(note.get("kind", "")),
            title=str(note.get("title", "")),
            rationale=str(note.get("rationale", "")),
            context=note.get("context") or {},
        )

    def _add_order(self, order: Any) -> None:
        assert self._store is not None
        self._store.add_order(order)

    def _add_position(self, position: Any) -> None:
        assert self._store is not None
        self._store.add_position(position)

    def _add_account(self, account: Any) -> None:
        assert self._store is not None
        self._store.add_account(account)

    def _write(self, what: str, obj: Any, write: Any) -> None:
        """One write, and **a failure here never reaches the trading path.**

        This actor is on the message bus the execution engine publishes to, so
        an exception escaping a handler is an exception in the middle of an
        order event. A full disk or a locked database must cost a row and a
        warning, never a fill - which is why the except is broad and says so
        rather than being narrowed to the errors sqlite happens to raise today.
        """
        if obj is None or self._store is None:
            return
        try:
            write(obj)
        except Exception as error:
            self.writes["failed"] += 1
            self.log.warning(f"could not persist a {what[:-1]}: {error}")
            return
        self.writes[what] += 1


def note(
    actor: Any,
    *,
    kind: str,
    title: str = "",
    rationale: str = "",
    context: dict[str, Any] | None = None,
) -> None:
    """Record a decision that placed nothing, from anywhere with a message bus.

    **Swallowed on failure, deliberately.** A record that cannot be written
    must not stop a trading loop or a promotion loop; the caller has already
    logged whatever it is doing.

    A plain mapping rather than a typed payload, because the only consumer is
    `CachePersister` and a dataclass here would have to be importable by every
    publisher - which is how the retired journal came to be a package that the
    dashboard, the node and the rules all had to agree on.
    """
    try:
        bus = actor.msgbus
    except AttributeError:
        return
    if bus is None:
        return
    try:
        stamp = int(actor.clock.timestamp_ns())
    except Exception:
        stamp = 0
    try:
        bus.publish(
            topic=NOTES,
            msg={
                "ts": stamp,
                "actor": str(getattr(actor, "id", "") or ""),
                "kind": kind,
                "title": title,
                "rationale": rationale,
                "context": context or {},
            },
        )
    except Exception:
        return
