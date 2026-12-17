"""A candle stream lost across a reconnect is asked for again rather than left silent.

The replay made one attempt per stream, so a resubscribe that timed out left that
symbol's candles dead until the next reconnect, and the gap it then closed was hours
long. Each test here pins one way back to a working stream, with its control.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from nautilus_trader.model.identifiers import InstrumentId, Venue

from till_infinity.venues.deriv.data import DerivDataClient
from till_infinity.venues.deriv.parsing.data import CandleCloser
from till_infinity.venues.deriv.websocket import client as ws_module
from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient
from till_infinity.venues.deriv.websocket.pool import DerivSocketPool

from .fake_server import FakeDeriv, until

CANDLES = {"ticks_history": "R_75", "style": "candles", "granularity": 60, "end": "latest"}


class Said:
    """A logger that keeps what it was told, by level."""

    def __init__(self) -> None:
        self.lines: dict[str, list[str]] = {}

    def __getattr__(self, level: str):
        return lambda message, *args, **kwargs: self.lines.setdefault(level, []).append(message)


def _client(url: str) -> tuple[DerivWebSocketClient, Said]:
    ws = DerivWebSocketClient(loop=asyncio.get_running_loop(), url=url, poll_secs=0.05)
    ws.set_handler(lambda msg: None)
    said = Said()
    ws._log = said
    return ws, said


def _replies(*script: str):
    """One reply per `ticks_history` asked: an id, "silent" for none, or an error code."""
    steps = iter(script)

    def reply(request: dict) -> dict | None:
        step = next(steps)
        if step == "silent":
            return None
        if step[0].isupper():
            return {"error": {"code": step, "message": step}}
        return {"subscription": {"id": step}}

    return reply


def _frame(sub_id: str) -> dict:
    return {
        "msg_type": "ohlc",
        "echo_req": {**CANDLES, "subscribe": 1, "req_id": 1},
        "subscription": {"id": sub_id},
        "ohlc": {"symbol": "R_75", "granularity": 60, "epoch": 1, "open_time": 0},
    }


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(ws_module, "RESUBSCRIBE_TIMEOUT_SECS", 0.2)
    monkeypatch.setattr(ws_module, "RESUBSCRIBE_BACKOFF_SECS", (0.05, 0.1))


@pytest.mark.parametrize(("script", "asked"), [(("c1", "silent", "c3"), 3), (("c1", "c2"), 2)])
async def test_a_resubscribe_that_goes_unanswered_is_retried_and_the_stream_resumes(
    fast, script, asked
) -> None:
    """Unanswered once after a drop, the stream is asked again and its new id maps back
    to the caller's handle. The control replays cleanly and sends exactly one request."""
    async with FakeDeriv() as server:
        server.on("ticks_history", _replies(*script))
        ws, _ = _client(server.url)
        await ws.connect()
        try:
            handle = await ws.subscribe(CANDLES)
            await server.drop_connections()
            await until(lambda: len(server.requests("ticks_history")) == asked)
            await asyncio.sleep(0.5)
            assert len(server.requests("ticks_history")) == asked
            assert ws.handle_of(_frame(script[-1])) == handle
        finally:
            await ws.disconnect()


@pytest.mark.parametrize(("code", "errors"), [("AlreadySubscribed", 0), ("InvalidSymbol", 1)])
async def test_a_stream_the_venue_already_holds_is_kept_without_an_error(
    fast, code, errors
) -> None:
    """`AlreadySubscribed` on replay means the venue kept the stream: no error, no retry,
    and its next frame re-keys the handle so `forget` names the live id. The control is a
    refusal asking again cannot fix, which is still logged as an error."""
    async with FakeDeriv() as server:
        server.on("ticks_history", _replies("c1", code))
        server.on("forget", {"forget": 1})
        ws, said = _client(server.url)
        await ws.connect()
        try:
            handle = await ws.subscribe(CANDLES)
            await server.drop_connections()
            await until(lambda: len(server.requests("ticks_history")) == 2)
            await asyncio.sleep(0.3)
            assert len(said.lines.get("error", [])) == errors
            assert len(server.requests("ticks_history")) == 2
            if code == "AlreadySubscribed":
                await server.push(_frame("held-7"))
                await until(lambda: ws.handle_of(_frame("held-7")) == handle)
                await ws.forget(handle)
                assert [r["forget"] for r in server.requests("forget")] == ["held-7"]
        finally:
            await ws.disconnect()


async def test_a_first_subscribe_the_venue_already_holds_returns_a_handle(fast) -> None:
    """A subscribe whose earlier attempt timed out but was placed is answered
    `AlreadySubscribed`; the stream exists, so the caller gets a handle, not an error."""
    async with FakeDeriv() as server:
        server.on("ticks", {"error": {"code": "AlreadySubscribed", "message": "held"}})
        ws, said = _client(server.url)
        await ws.connect()
        try:
            assert await ws.subscribe({"ticks": "R_75"}) is not None
            assert "error" not in said.lines
        finally:
            await ws.disconnect()


def _watched(resubscribed: list[str], connected: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        _bar_handles={},
        _bar_seen={},
        _bar_silent_trips={},
        _bar_types={},
        _closer=CandleCloser(),
        _venue=Venue("DERIV"),
        _ws_client=SimpleNamespace(
            is_connected=lambda: connected,
            resubscribe=lambda handle: asyncio.sleep(0, resubscribed.append(handle)),
        ),
        _log=Said(),
    )


async def test_a_silent_candle_stream_is_resubscribed_by_the_watchdog() -> None:
    """Two one-minute streams: R_75 silent for 200s, past its two bars, is resubscribed
    with one warning naming it; R_10, fed a frame through `_handle_ohlc`, is the control."""
    resubscribed: list[str] = []
    stub = _watched(resubscribed)
    silent, fed = (
        (InstrumentId.from_str("R_75.DERIV"), 60),
        (InstrumentId.from_str("R_10.DERIV"), 60),
    )
    stub._bar_handles = {silent: "h-silent", fed: "h-fed"}
    now = time.monotonic()
    stub._bar_seen = {silent: now - 200, fed: now - 200}
    DerivDataClient._handle_ohlc(stub, {"symbol": "R_10", "granularity": 60, "epoch": 1})

    await DerivDataClient._check_candle_streams(stub, now + 30)
    assert resubscribed == ["h-silent"]
    warnings = stub._log.lines["warning"]
    assert len(warnings) == 1
    assert "R_75" in warnings[0]

    await DerivDataClient._check_candle_streams(stub, now + 60)
    assert resubscribed == ["h-silent"], "asked again before the doubled wait"


async def test_the_watchdog_leaves_streams_alone_while_the_socket_is_down() -> None:
    """With the socket down the reconnect replays every stream, so the watchdog asks
    nothing; the connected control asks for the same silent stream."""
    for connected, expected in ((False, []), (True, ["h"])):
        resubscribed: list[str] = []
        stub = _watched(resubscribed, connected)
        key = (InstrumentId.from_str("R_75.DERIV"), 60)
        stub._bar_handles = {key: "h"}
        stub._bar_seen = {key: 0.0}
        await DerivDataClient._check_candle_streams(stub, 1_000.0)
        assert resubscribed == expected


async def test_the_pool_resubscribes_a_stream_on_its_own_socket(fast) -> None:
    """The node holds a pool, so the watchdog's call goes through it: the old id is
    forgotten and the new one maps back to the pool's handle."""
    async with FakeDeriv() as server:
        server.on("ticks_history", _replies("c1", "c2"))
        server.on("forget", {"forget": 1})
        pool = DerivSocketPool(
            lambda: DerivWebSocketClient(
                loop=asyncio.get_running_loop(), url=server.url, poll_secs=0.05
            )
        )
        pool.set_handler(lambda msg: None)
        await pool.connect()
        try:
            handle = await pool.subscribe(CANDLES)
            await pool.resubscribe(handle)
            assert [r["forget"] for r in server.requests("forget")] == ["c1"]
            assert pool.handle_of(_frame("c2")) == handle
        finally:
            await pool.disconnect()
