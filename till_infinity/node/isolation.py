"""One venue that cannot connect is dropped, and the node trades the rest.

Nautilus starts the trader only once every registered client reports connected, so
one client whose `_connect` raises holds every venue's desks unstarted until
`NODE_CONNECT_TIMEOUT`, and `live.abandon_unstarted` then leaves. `Isolation` takes
the failed venue's clients out of both engines and its desks and actors out of the
trader inside that wait, so the kernel waits only for the venues that answered.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from till_infinity import venues as _venues

log = logging.getLogger(__name__)

#: A venue's first connect is cut off at this share of `NODE_CONNECT_TIMEOUT`, so a
#: hung venue is dropped before the kernel gives up on all of them.
DEADLINE_SHARE = 0.9


def refusals(names: tuple[str, ...]) -> dict[str, str]:
    """Each venue its settings already refuse, with the reason. Pure: logs nothing."""
    found = {}
    for venue in names:
        reason = _venues.refusal(venue)
        if reason:
            found[venue] = reason
    return found


def venue_of(component: Any) -> str:
    """The venue a desk trades, from its `instrument_id`, or "" where it names none."""
    found = getattr(getattr(component, "config", None), "instrument_id", None)
    return str(found.venue) if found is not None else ""


class Isolation:
    """Which venues are down and why, and the means to drop one from a built node."""

    def __init__(self, names: tuple[str, ...], timeout: float) -> None:
        self.venues = tuple(names)
        self.deadline = max(1.0, float(timeout) * DEADLINE_SHARE)
        self.down: dict[str, str] = {}
        #: Desks taken off the trader, so the heartbeat's count stays the running one.
        self.removed = 0
        self._clients: dict[str, list[tuple[str, Any]]] = {}
        self._node: Any = None

    @property
    def primary(self) -> str:
        """The first venue in `TRADING_VENUES`: the one whose loss fails the healthcheck."""
        return self.venues[0] if self.venues else ""

    def up(self) -> tuple[str, ...]:
        return tuple(venue for venue in self.venues if venue not in self.down)

    def bind(self, node: Any) -> None:
        self._node = node

    def guard(self, venue: str, factory: Any, half: str) -> Any:
        """`factory`, with every client it builds watched for its first connect."""
        if factory is None:
            return None
        isolation = self

        class Guarded(factory):
            @staticmethod
            def create(*args: Any, **kwargs: Any) -> Any:
                client = factory.create(*args, **kwargs)
                isolation.watch(venue, client, half)
                return client

        Guarded.__name__ = Guarded.__qualname__ = factory.__name__
        return Guarded

    def watch(self, venue: str, client: Any, half: str) -> None:
        """Drop `venue` if this client's first `_connect` raises or outlasts the deadline.

        Set on the instance because Nautilus calls `self._connect()` from `connect()`.
        Only the first call is guarded: a later reconnect failing is the client's own to
        retry, and dropping a venue mid-session would strand its open positions.
        """
        self._clients.setdefault(venue, []).append((half, client))
        original = client._connect
        first = [True]

        async def _connect() -> None:
            if not first[0]:
                return await original()
            first[0] = False
            try:
                return await asyncio.wait_for(original(), timeout=self.deadline)
            except TimeoutError:
                self.drop(venue, f"{half} client did not connect within {self.deadline:.0f}s")
                raise
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.drop(venue, f"{half} client failed to connect: {type(exc).__name__}: {exc}")
                # Re-raised: swallowed, Nautilus would mark the client connected.
                raise

        client._connect = _connect

    def refuse(self, venue: str, reason: str) -> None:
        """Record a venue its settings refused, before anything was built for it."""
        self.drop(venue, reason)

    def drop(self, venue: str, reason: str) -> None:
        if venue in self.down:
            return
        self.down[venue] = reason[:400]
        said = (
            f"venue {venue} DROPPED: {self.down[venue].rstrip('.')}. Its desks are not started; "
            f"still trading: {', '.join(self.up()) or 'nothing'}"
        )
        if self._node is None:
            log.error(said)
            return
        self._node.kernel.logger.error(said)
        self._detach(venue)

    def _detach(self, venue: str) -> None:
        kernel = self._node.kernel
        for half, client in self._clients.get(venue, []):
            engine = kernel.exec_engine if half == "execution" else kernel.data_engine
            with contextlib.suppress(Exception):
                engine.deregister_client(client)
            with contextlib.suppress(Exception):
                client.disconnect()
        trader = self._node.trader
        for strategy in list(trader.strategies()):
            if venue_of(strategy) == venue:
                trader.remove_strategy(strategy.id)
                self.removed += 1
        for actor in list(trader.actors()):
            if str(actor.id).endswith(f"-{venue}"):
                trader.remove_actor(actor.id)

    def reading(self) -> dict[str, Any]:
        """What the heartbeat writes about the venues."""
        return {"venues": list(self.venues), "primary": self.primary, "down": dict(self.down)}
