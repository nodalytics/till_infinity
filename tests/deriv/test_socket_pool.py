"""A node can hold more streams than Deriv allows on one connection.

Deriv allows 50 subscriptions a connection (measured; the 51st is refused). On tis that
left zones and bands without candles on 5 of 13 symbols and kept deriv_binary off. The
pool opens another socket when one is full; run against a local Deriv holding the same cap.
"""

from __future__ import annotations

import asyncio

from till_infinity.venues.deriv.websocket import pool as pool_mod
from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient
from till_infinity.venues.deriv.websocket.pool import DerivSocketPool

from .fake_server import FakeDeriv, until


def _numbered():
    count = iter(range(1, 10_000))
    return lambda request: {"subscription": {"id": f"s{next(count)}"}}


def _pool(url, frames):
    loop = asyncio.get_running_loop()
    pool = DerivSocketPool(lambda: DerivWebSocketClient(loop=loop, url=url, poll_secs=0.05))
    pool.set_handler(frames.append)
    return pool


async def test_more_streams_than_one_socket_holds_open_on_a_second(monkeypatch) -> None:
    """Cap 5 a connection, 4 placed per socket: 10 streams open on 3 sockets, none
    refused. One socket (the control, the pool held to one) refuses the rest."""
    monkeypatch.setattr(pool_mod, "PER_SOCKET", 4)
    from till_infinity.venues.deriv.websocket import client as ws_client

    monkeypatch.setattr(ws_client, "SUBSCRIBE_BACKOFF_SECS", 0.01)
    for most, opened, sockets in ((4, 10, 3), (1, 5, 1)):
        monkeypatch.setattr(pool_mod, "MAX_SOCKETS", most)
        async with FakeDeriv() as server:
            server.cap = 5
            server.on("ticks", _numbered())
            frames: list = []
            pool = _pool(server.url, frames)
            await pool.connect()
            try:
                handles = [await pool.subscribe({"ticks": f"S{i}"}) for i in range(10)]
                assert sum(h is not None for h in handles) == opened
                assert pool.sockets == sockets
            finally:
                await pool.disconnect()


async def test_a_frame_reaches_its_own_stream_whichever_socket_carries_it(monkeypatch) -> None:
    """Frames from the second socket map to their own handle; a forgotten stream's
    handle no longer maps."""
    monkeypatch.setattr(pool_mod, "PER_SOCKET", 2)
    async with FakeDeriv() as server:
        server.on("ticks", _numbered())
        frames: list = []
        pool = _pool(server.url, frames)
        await pool.connect()
        try:
            handles = [await pool.subscribe({"ticks": f"S{i}"}) for i in range(3)]
            assert pool.sockets == 2
            await until(lambda: len(frames) >= 3, timeout=5.0)
            mapped = [pool.handle_of(f) for f in frames]
            assert set(mapped) == set(handles)
            third = next(f for f in frames if pool.handle_of(f) == handles[2])
            await pool.forget(handles[2])
            assert pool.handle_of(third) is None
            assert (
                pool.handle_of(next(f for f in frames if pool.handle_of(f) == handles[0]))
                == handles[0]
            )
        finally:
            await pool.disconnect()


async def test_streams_asked_for_at_once_spread_over_sockets(monkeypatch) -> None:
    """Found against Deriv's real socket: a node subscribes everything at once, and a pool
    that counted a socket's streams only once each completed put all 50 on the first
    socket and had the rest refused. Ten at once, four a socket, cap five: three sockets,
    none refused."""
    monkeypatch.setattr(pool_mod, "PER_SOCKET", 4)
    from till_infinity.venues.deriv.websocket import client as ws_client

    monkeypatch.setattr(ws_client, "SUBSCRIBE_BACKOFF_SECS", 0.01)
    async with FakeDeriv() as server:
        server.cap = 5
        server.on("ticks", _numbered())
        frames: list = []
        pool = _pool(server.url, frames)
        await pool.connect()
        try:
            handles = await asyncio.gather(*(pool.subscribe({"ticks": f"S{i}"}) for i in range(10)))
            assert all(h is not None for h in handles)
            assert pool.sockets == 3
        finally:
            await pool.disconnect()
