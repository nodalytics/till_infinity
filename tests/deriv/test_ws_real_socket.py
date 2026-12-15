"""The Deriv WebSocket client against a real socket, with the pyo3 transport unmocked.

Every other client test stubs `_client`, which is how `connect()` came to pass
`handler=` to a `WebSocketConfig` that does not take one: a `TypeError` on the
first line of a live session, invisible to 287 green tests.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from till_infinity.venues.deriv.common.errors import DerivNoReplyError, DerivNotSentError
from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient

from .fake_server import FakeDeriv, until


def _client(url, frames: list[dict] | None = None) -> DerivWebSocketClient:
    ws = DerivWebSocketClient(loop=asyncio.get_running_loop(), url=url, poll_secs=0.05)
    ws.set_handler((frames if frames is not None else []).append)
    return ws


def _numbered(prefix: str):
    count = iter(range(1, 1_000))

    def reply(request: dict) -> dict:
        return {"subscription": {"id": f"{prefix}{next(count)}"}}

    return reply


async def test_a_request_gets_its_own_reply_and_sends_no_auth_frame() -> None:
    """`send` resolves on its req_id; the new API has no `authorize`, so none is sent."""
    async with FakeDeriv() as server:
        server.on("time", {"time": 1_700_000_000})
        ws = _client(server.url)
        await ws.connect()
        try:
            reply = await ws.send({"time": 1}, timeout=5.0)
            assert reply["time"] == 1_700_000_000
            assert reply["req_id"] == server.requests("time")[0]["req_id"]
            assert server.requests("authorize") == []
        finally:
            await ws.disconnect()


async def test_stream_frames_reach_the_handler_on_the_event_loop() -> None:
    """A pushed frame arrives at the handler on the loop thread, where asyncio state is safe."""
    async with FakeDeriv() as server:
        seen_on: list[bool] = []
        loop = asyncio.get_running_loop()

        def handler(msg: dict) -> None:
            try:
                seen_on.append(asyncio.get_running_loop() is loop)
            except RuntimeError:
                seen_on.append(False)

        ws = DerivWebSocketClient(loop=loop, url=server.url)
        ws.set_handler(handler)
        await ws.connect()
        try:
            await server.push({"msg_type": "tick", "tick": {"symbol": "R_10", "quote": 1.0}})
            await until(lambda: bool(seen_on))
            assert seen_on == [True]
        finally:
            await ws.disconnect()


async def test_each_connection_fetches_a_fresh_url() -> None:
    """A trading URL is a single-use password, so a reconnect must ask for a new one."""
    async with FakeDeriv() as server:
        issued: list[str] = []

        async def otp() -> str:
            issued.append(f"{server.url}?otp={len(issued) + 1}")
            return issued[-1]

        ws = _client(otp)
        await ws.connect()
        try:
            await server.drop_connections()
            await until(lambda: len(server.query) == 2)
            assert server.query == ["/websockets/v3?otp=1", "/websockets/v3?otp=2"]
            assert ws.safe_url == server.url
        finally:
            await ws.disconnect()


async def test_reconnect_replays_live_subscriptions_and_forget_uses_the_new_id() -> None:
    """After a drop the stream is replayed, and `forget` names the id Deriv just issued."""
    async with FakeDeriv() as server:
        server.on("ticks", _numbered("tick-"))
        server.on("forget", {"forget": 1})
        ws = _client(server.url)
        reconnected: list[bool] = []

        async def on_reconnect() -> None:
            reconnected.append(True)

        ws.set_reconnect_handler(on_reconnect)
        await ws.connect()
        try:
            handle = await ws.subscribe({"ticks": "R_10"})
            assert handle is not None
            await server.drop_connections()
            await until(lambda: len(server.requests("ticks")) == 2 and bool(reconnected))
            await ws.forget(handle)
            assert [r["forget"] for r in server.requests("forget")] == ["tick-2"]
        finally:
            await ws.disconnect()


async def test_a_forgotten_subscription_is_not_replayed() -> None:
    """Forgetting a stream removes it from the replay list, so a reconnect does not revive it."""
    async with FakeDeriv() as server:
        server.on("ticks", _numbered("tick-"))
        server.on("forget", {"forget": 1})
        ws = _client(server.url)
        await ws.connect()
        try:
            dead = await ws.subscribe({"ticks": "R_10"})
            await ws.subscribe({"ticks": "R_25"})
            await ws.forget(dead)
            await server.drop_connections()
            await until(lambda: len(server.requests("ticks")) == 3)
            await asyncio.sleep(0.2)
            assert [r["ticks"] for r in server.requests("ticks")] == ["R_10", "R_25", "R_25"]
        finally:
            await ws.disconnect()


async def test_unanswered_and_unsent_requests_raise_different_errors() -> None:
    """A request that left and got no reply is `DerivNoReplyError`; one that never left is
    `DerivNotSentError`.

    The difference decides whether a buy may be reported rejected.
    """
    async with FakeDeriv() as server:
        server.on("buy", lambda request: None)
        ws = _client(server.url)
        await ws.connect()
        try:
            with pytest.raises(DerivNoReplyError):
                await ws.send({"buy": "p1", "price": 1}, timeout=0.2)
        finally:
            await ws.disconnect()
        with pytest.raises(DerivNotSentError):
            await ws.send({"buy": "p1", "price": 1})


async def test_a_reply_lost_to_a_dropped_socket_is_no_reply_not_a_timeout_wait() -> None:
    """A socket that dies with a request in flight fails it at once as `DerivNoReplyError`."""
    async with FakeDeriv() as server:
        server.on("buy", lambda request: None)
        ws = _client(server.url)
        await ws.connect()
        try:
            pending = asyncio.ensure_future(ws.send({"buy": "p1", "price": 1}, timeout=30.0))
            await until(lambda: bool(server.requests("buy")))
            await server.drop_connections()
            with pytest.raises(DerivNoReplyError):
                await asyncio.wait_for(pending, timeout=5.0)
        finally:
            await ws.disconnect()


def test_old_history_is_charged_to_the_thirty_a_minute_bucket():
    """Deriv charges `ticks_history` reaching back over 60 days to the bucket
    `statement` uses; recent history is the control and is not."""
    from till_infinity.venues.deriv.websocket.client import _rate_key

    now = int(time.time())
    old = _rate_key({"ticks_history": "R_75", "start": now - 90 * 86_400, "end": "latest"})
    recent = _rate_key({"ticks_history": "R_75", "start": now - 86_400, "end": "latest"})
    assert old == _rate_key({"statement": 1})
    assert recent == _rate_key({"ticks": "R_75"})
    assert old != recent


async def test_a_failed_connect_does_not_put_the_one_time_password_in_the_error(
    monkeypatch,
) -> None:
    """The trading URL's OTP may still be valid when the connect fails, and every
    caller logs the error. A refused connection does not quote the URL, so the
    transport's error is planted quoting it, as a handshake or TLS failure can."""
    from till_infinity.venues.deriv.websocket import client as module

    url = "wss://host.invalid/trading/v1/options/ws/demo?otp=SECRET123"

    async def refuse(*args, **kwargs):
        raise RuntimeError(f"handshake to {url} failed: HTTP 403")

    monkeypatch.setattr(module.WebSocketClient, "connect", refuse)
    with pytest.raises(ConnectionError) as err:
        await _client(url).connect()
    assert "SECRET123" not in str(err.value)
    assert err.value.__suppress_context__
    assert "host.invalid/trading/v1/options/ws/demo" in str(err.value)
    assert "HTTP 403" in str(err.value)


def _refused_then_open(refusals: int):
    asked = iter(range(1, 1_000))

    def reply(request: dict) -> dict:
        n = next(asked)
        if n <= refusals:
            return {
                "error": {
                    "code": "SubscriptionLimitExceeded",
                    "message": "subscription limit exceeded",
                }
            }
        return {"subscription": {"id": f"ok{n}"}}

    return reply


async def test_a_refused_subscription_is_asked_again_until_it_opens(monkeypatch) -> None:
    """Found on the live node: Deriv refused 11 subscriptions with SubscriptionLimitExceeded
    and the node ran seven hours without data. Refused twice then accepted, the stream
    opens on the third ask. With one attempt (the control) it stays shut."""
    from till_infinity.venues.deriv.websocket import client as ws_client

    monkeypatch.setattr(ws_client, "SUBSCRIBE_BACKOFF_SECS", 0.01)
    for attempts, opened in ((6, True), (1, False)):
        monkeypatch.setattr(ws_client, "SUBSCRIBE_ATTEMPTS", attempts)
        async with FakeDeriv() as server:
            server.on("ticks", _refused_then_open(2))
            ws = _client(server.url)
            await ws.connect()
            try:
                handle = await ws.subscribe({"ticks": "R_75"})
                assert (handle is not None) is opened
                assert len(server.requests("ticks")) == (3 if opened else 1)
            finally:
                await ws.disconnect()


async def test_an_error_that_retrying_cannot_fix_is_not_retried(monkeypatch) -> None:
    """InvalidSymbol will not change by asking again: one request, no handle."""
    from till_infinity.venues.deriv.websocket import client as ws_client

    monkeypatch.setattr(ws_client, "SUBSCRIBE_BACKOFF_SECS", 0.01)
    async with FakeDeriv() as server:
        server.on("ticks", {"error": {"code": "InvalidSymbol", "message": "no"}})
        ws = _client(server.url)
        await ws.connect()
        try:
            assert await ws.subscribe({"ticks": "NOPE"}) is None
            assert len(server.requests("ticks")) == 1
        finally:
            await ws.disconnect()
