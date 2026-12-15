"""A local Deriv WebSocket server speaking the JSON protocol, for tests that need the real socket.

Replies echo `req_id` and `msg_type` as Deriv does. A test installs a reply per
request type with `on(...)`, and pushes stream frames with `push(...)`. Every
request received is kept in `received`, in order.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import Any

import orjson
import websockets

Reply = dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any] | None]


class FakeDeriv:
    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        self.query: list[str] = []
        #: Every request the server parsed, so a test can count sends and not only streams.
        self.seen: list[dict] = []
        self._replies: dict[str, Reply] = {"ping": {"ping": "pong"}}
        self._conns: set[Any] = set()
        #: Subscriptions one connection may hold, as Deriv's 50; None is unlimited.
        self.cap: int | None = None
        self._server: Any = None
        self.port = 0

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/websockets/v3"

    def on(self, msg_type: str, reply: Reply) -> None:
        """Answer requests whose first key is `msg_type`; a callable returning None stays silent."""
        self._replies[msg_type] = reply

    def requests(self, msg_type: str) -> list[dict[str, Any]]:
        return [r for r in self.received if msg_type in r]

    async def push(self, frame: dict[str, Any]) -> None:
        for conn in list(self._conns):
            await conn.send(orjson.dumps(frame).decode())

    async def drop_connections(self) -> None:
        for conn in list(self._conns):
            await conn.close()

    async def __aenter__(self) -> FakeDeriv:
        self._server = await websockets.serve(self._serve, "127.0.0.1", 0)
        self.port = next(iter(self._server.sockets)).getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._server.close()
        with contextlib.suppress(Exception):
            await self._server.wait_closed()

    async def _serve(self, conn: Any) -> None:
        self._conns.add(conn)
        self.query.append(conn.request.path)
        held = 0
        try:
            async for raw in conn:
                request = orjson.loads(raw)
                self.received.append(request)
                msg_type = next(iter(request))
                self.seen.append(request)
                reply = self._replies.get(msg_type)
                body = reply(request) if callable(reply) else reply
                if request.get("subscribe") and body is not None and "error" not in body:
                    held += 1
                    if self.cap is not None and held > self.cap:
                        held -= 1
                        body = {"error": {"code": "SubscriptionLimitExceeded",
                                          "message": "subscription limit exceeded"}}  # fmt: skip
                if body is None:
                    continue
                frame = {"msg_type": msg_type, "echo_req": request, **body}
                if "req_id" in request:
                    frame["req_id"] = request["req_id"]
                await conn.send(orjson.dumps(frame).decode())
        except websockets.ConnectionClosed:
            pass
        finally:
            self._conns.discard(conn)


async def until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    """Wait for a condition the socket thread will make true, failing loudly on timeout."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached before timeout")
        await asyncio.sleep(0.01)
