"""Several Deriv sockets behind one client's interface, so a node can hold more streams.

Deriv allows 50 subscriptions a connection (measured: the 51st is refused with
SubscriptionLimitExceeded). Requests go to the first socket; each subscription goes to the
first socket with room, and a new socket is opened when none has any.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient

#: Subscriptions placed on one socket, under Deriv's 50 to leave room for its own.
PER_SOCKET = 45
MAX_SOCKETS = 4


class DerivSocketPool:
    def __init__(self, make: Callable[[], DerivWebSocketClient]) -> None:
        self._make = make
        self._clients: list[DerivWebSocketClient] = [make()]
        self._handler: Callable[[dict[str, Any]], None] | None = None
        self._on_reconnect: Callable[[], Awaitable[None]] | None = None
        self._listeners: list[tuple[str, Callable[[dict[str, Any]], None]]] = []
        self._streams: dict[str, tuple[DerivWebSocketClient, str]] = {}
        self._handles = 0
        self._connected = False
        #: Slots taken per socket, counted when a socket is chosen rather than when its
        #: subscription completes: a node subscribes everything at once, and counting on
        #: completion put all 50 of production's streams on the first socket.
        self._placed: dict[int, int] = {}
        self._choosing = asyncio.Lock()

    @property
    def safe_url(self) -> str:
        return self._clients[0].safe_url

    @property
    def sockets(self) -> int:
        return len(self._clients)

    def is_connected(self) -> bool:
        return self._clients[0].is_connected()

    def set_handler(self, handler: Callable[[dict[str, Any]], None]) -> None:
        self._handler = handler
        for client in self._clients:
            client.set_handler(handler)

    def set_reconnect_handler(self, handler: Callable[[], Awaitable[None]]) -> None:
        self._on_reconnect = handler
        for client in self._clients:
            client.set_reconnect_handler(handler)

    def add_listener(self, msg_type: str, listener: Callable[[dict[str, Any]], None]) -> None:
        self._listeners.append((msg_type, listener))
        for client in self._clients:
            client.add_listener(msg_type, listener)

    def remove_listener(self, msg_type: str, listener: Callable[[dict[str, Any]], None]) -> None:
        self._listeners = [(t, f) for t, f in self._listeners if (t, f) != (msg_type, listener)]
        for client in self._clients:
            client.remove_listener(msg_type, listener)

    async def connect(self) -> None:
        await self._clients[0].connect()
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False
        for client in self._clients:
            await client.disconnect()

    async def send(self, request: dict[str, Any], *, timeout: float = 10.0) -> dict[str, Any]:
        return await self._clients[0].send(request, timeout=timeout)

    async def call(self, request: dict[str, Any], *, timeout: float = 10.0) -> Any:
        return await self._clients[0].call(request, timeout=timeout)

    async def server_time(self) -> int:
        return await self._clients[0].server_time()

    async def _with_room(self) -> DerivWebSocketClient | None:
        """A socket with a free slot, taken before this returns, or None where none has one.

        **`at_capacity` before the slots.** `PER_SOCKET` is a guess at the venue's cap
        and the venue's refusal is the fact, so a socket it has called full is skipped
        however few slots this side has placed on it.
        """
        async with self._choosing:
            for client in self._clients:
                if not client.at_capacity and self._placed.get(id(client), 0) < PER_SOCKET:
                    break
            else:
                if len(self._clients) >= MAX_SOCKETS:
                    # Nothing left to open, so keep asking the emptiest socket the venue
                    # has not refused: `PER_SOCKET` sits under the cap and its "no" settles
                    # the matter. None only once every socket has refused.
                    spare = [c for c in self._clients if not c.at_capacity]
                    if not spare:
                        return None
                    client = min(spare, key=lambda c: self._placed.get(id(c), 0))
                else:
                    client = self._make()
                    if self._handler is not None:
                        client.set_handler(self._handler)
                    if self._on_reconnect is not None:
                        client.set_reconnect_handler(self._on_reconnect)
                    for msg_type, listener in self._listeners:
                        client.add_listener(msg_type, listener)
                    await client.connect()
                    self._clients.append(client)
            self._placed[id(client)] = self._placed.get(id(client), 0) + 1
            return client

    async def _on_reserved(
        self,
        client: DerivWebSocketClient,
        request: dict[str, Any],
        timeout: float,
        *,
        retry_full: bool,
    ) -> str | None:
        """Subscribe on a socket whose slot is already taken, freeing it unless it opens."""
        try:
            inner = await client.subscribe(request, timeout=timeout, retry_full=retry_full)
        except BaseException:
            self._placed[id(client)] -= 1
            raise
        if inner is None:
            self._placed[id(client)] -= 1
            return None
        return self._record(client, inner)

    async def subscribe(self, request: dict[str, Any], *, timeout: float = 10.0) -> str | None:
        """Open a stream on a socket with room, or None where the pool has none left.

        A socket refusing for want of room is marked and the stream asked of the next,
        which terminates: every refusal takes one socket out of the running.
        """
        while (client := await self._with_room()) is not None:
            handle = await self._on_reserved(client, request, timeout, retry_full=False)
            if handle is not None:
                return handle
            if not client.at_capacity:
                return None
        # Every socket refused and none left to open. That cap may be the account's
        # rather than the connection's - 51 restarts once left stale streams holding
        # it - and those expire, so the emptiest socket is asked once more, with the
        # client's own backoff this time.
        if not self._clients:
            return None
        last = min(self._clients, key=lambda c: self._placed.get(id(c), 0))
        async with self._choosing:
            self._placed[id(last)] = self._placed.get(id(last), 0) + 1
        return await self._on_reserved(last, request, timeout, retry_full=True)

    def _record(self, client: DerivWebSocketClient, inner: str) -> str:
        self._handles += 1
        handle = f"pool-{self._handles}"
        self._streams[handle] = (client, inner)
        return handle

    def handle_of(self, frame: dict[str, Any]) -> str | None:
        """The handle a frame belongs to: subscription ids are unique across sockets."""
        for client in self._clients:
            inner = client.handle_of(frame)
            if inner is None:
                continue
            for handle, (owner, mine) in self._streams.items():
                if owner is client and mine == inner:
                    return handle
        return None

    async def resubscribe(self, handle: str) -> None:
        stream = self._streams.get(handle)
        if stream is not None:
            await stream[0].resubscribe(stream[1])

    async def forget(self, handle: str) -> None:
        stream = self._streams.pop(handle, None)
        if stream is not None:
            self._placed[id(stream[0])] -= 1
            await stream[0].forget(stream[1])

    async def forget_all(self, stream_type: str) -> None:
        for client in self._clients:
            await client.forget_all(stream_type)
        self._streams = {h: (c, i) for h, (c, i) in self._streams.items() if i in c.live_handles}
        self._placed = {
            id(c): sum(1 for o, _ in self._streams.values() if o is c) for c in self._clients
        }
