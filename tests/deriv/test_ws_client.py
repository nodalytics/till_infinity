"""
Tests for DerivWebSocketClient._intercept_handler — verifies that JSON-RPC
response frames resolve the matching ``req_id`` future and that every frame
is forwarded to the user-supplied handler.
"""

from __future__ import annotations

import asyncio

import msgspec

from till_infinity.venues.deriv.common.credentials import DerivCredentials
from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient


def _build_ws() -> tuple[DerivWebSocketClient, asyncio.AbstractEventLoop]:
    loop = asyncio.new_event_loop()
    creds = DerivCredentials(app_id="1001", auth_token=None)
    ws = DerivWebSocketClient(
        clock=None,  # type: ignore[arg-type]  — not used by intercept logic
        credentials=creds,
        loop=loop,
    )
    return ws, loop


def _encode(msg: dict) -> bytes:
    return msgspec.json.encode(msg)


def test_intercept_resolves_pending_future() -> None:
    ws, loop = _build_ws()
    try:
        future = loop.create_future()
        ws._pending[42] = future
        ws.set_handler(lambda msg: None)

        ws._intercept_handler(
            _encode({"msg_type": "balance", "req_id": 42, "balance": {"balance": 100}}),
        )

        assert future.done()
        resolved = future.result()
        assert resolved["req_id"] == 42
        assert resolved["balance"]["balance"] == 100
    finally:
        loop.close()


def test_intercept_forwards_streaming_frame_to_handler() -> None:
    ws, loop = _build_ws()
    try:
        received: list[dict] = []
        ws.set_handler(received.append)

        frame = _encode(
            {
                "msg_type": "tick",
                "tick": {"symbol": "R_50", "epoch": 1700000000, "quote": 100.5},
            },
        )
        ws._intercept_handler(frame)

        assert len(received) == 1
        assert received[0]["msg_type"] == "tick"
        assert received[0]["tick"]["symbol"] == "R_50"
    finally:
        loop.close()


def test_intercept_forwards_rpc_response_to_handler_too() -> None:
    """
    Response frames with a req_id resolve the future AND are forwarded. This
    lets streaming subscriptions (which share the req_id with their initial
    subscribe response) be caught by the consumer handler.
    """
    ws, loop = _build_ws()
    try:
        future = loop.create_future()
        ws._pending[7] = future
        received: list[dict] = []
        ws.set_handler(received.append)

        ws._intercept_handler(
            _encode(
                {
                    "msg_type": "tick",
                    "req_id": 7,
                    "subscription": {"id": "sub-1"},
                    "tick": {"symbol": "R_50", "quote": 1.0},
                },
            ),
        )

        assert future.done()
        assert len(received) == 1
    finally:
        loop.close()


def test_intercept_swallows_undecodable_frame() -> None:
    ws, loop = _build_ws()
    try:
        received: list[dict] = []
        ws.set_handler(received.append)

        # Non-JSON payload — should not raise and should not invoke the handler.
        ws._intercept_handler(b"not-valid-json")

        assert received == []
    finally:
        loop.close()


def test_intercept_ignores_frame_without_req_id_match() -> None:
    ws, loop = _build_ws()
    try:
        future = loop.create_future()
        ws._pending[99] = future  # Pending id that won't match.
        received: list[dict] = []
        ws.set_handler(received.append)

        ws._intercept_handler(_encode({"msg_type": "ping", "req_id": 1}))

        assert not future.done()
        assert len(received) == 1
    finally:
        loop.close()


def test_intercept_tolerates_handler_exception() -> None:
    """An exception from the user handler must not crash the WS listener."""
    ws, loop = _build_ws()
    try:

        def _bad_handler(_msg: dict) -> None:
            raise RuntimeError("consumer bug")

        ws.set_handler(_bad_handler)
        # Should not raise.
        ws._intercept_handler(_encode({"msg_type": "tick", "tick": {}}))
    finally:
        loop.close()


def test_legacy_url_gets_app_id_appended() -> None:
    ws, loop = _build_ws()
    try:
        assert "app_id=1001" in ws.url
    finally:
        loop.close()


def test_otp_url_is_used_verbatim() -> None:
    loop = asyncio.new_event_loop()
    try:
        creds = DerivCredentials(app_id="1001", auth_token=None)
        ws = DerivWebSocketClient(
            clock=None,  # type: ignore[arg-type]
            credentials=creds,
            loop=loop,
            otp_url="wss://example.deriv.com/authed?otp=xyz",
        )
        assert ws.url == "wss://example.deriv.com/authed?otp=xyz"
    finally:
        loop.close()
