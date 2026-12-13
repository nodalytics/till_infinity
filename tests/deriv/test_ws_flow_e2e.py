"""
End-to-end tests for DerivWebSocketClient — drives the real ``send`` /
``subscribe`` / ``_intercept_handler`` code paths with a stubbed transport
(``send_text`` as AsyncMock) so req_id matching, subscription replay on
reconnect, and future resolution all run for real.

No mocks at the DerivWebSocketClient boundary — only at the pyo3 ``_client``.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import msgspec
import pytest

from till_infinity.venues.deriv.common.credentials import DerivCredentials
from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient


def _install_stub_transport(ws: DerivWebSocketClient) -> MagicMock:
    """Attach a stubbed pyo3 client so send_text + is_active work."""
    stub = MagicMock()
    stub.send_text = AsyncMock()
    stub.is_active = MagicMock(return_value=True)
    stub.disconnect = AsyncMock()
    ws._client = stub
    return stub


def _extract_sent_payload(stub: MagicMock, index: int = -1) -> dict:
    call = stub.send_text.await_args_list[index]
    (raw,) = call.args
    return msgspec.json.decode(raw)


@pytest.mark.asyncio
async def test_send_resolves_via_intercept_handler() -> None:
    loop = asyncio.get_event_loop()
    ws = DerivWebSocketClient(
        clock=None,  # type: ignore[arg-type]
        credentials=DerivCredentials(app_id="1001", auth_token="tok"),
        loop=loop,
    )
    ws.set_handler(lambda _msg: None)
    stub = _install_stub_transport(ws)

    send_task = asyncio.create_task(ws.send({"ping": 1}))
    # Yield once so send_text runs and enqueues the request.
    await asyncio.sleep(0)

    sent = _extract_sent_payload(stub)
    assert sent["ping"] == 1
    req_id = sent["req_id"]

    # Simulate the server responding with a matching req_id.
    ws._intercept_handler(msgspec.json.encode({"msg_type": "pong", "req_id": req_id}))
    result = await send_task
    assert result["msg_type"] == "pong"
    assert result["req_id"] == req_id


@pytest.mark.asyncio
async def test_subscribe_stores_sub_id_and_replays_on_reconnect() -> None:
    loop = asyncio.get_event_loop()
    ws = DerivWebSocketClient(
        clock=None,  # type: ignore[arg-type]
        credentials=DerivCredentials(app_id="1001", auth_token="tok"),
        loop=loop,
    )
    frames: list[dict] = []
    ws.set_handler(frames.append)
    stub = _install_stub_transport(ws)

    # First subscribe.
    sub_task = asyncio.create_task(ws.subscribe({"ticks": "R_50"}))
    await asyncio.sleep(0)
    sent = _extract_sent_payload(stub)
    assert sent == {"ticks": "R_50", "subscribe": 1, "req_id": sent["req_id"]}

    ws._intercept_handler(
        msgspec.json.encode(
            {
                "msg_type": "tick",
                "req_id": sent["req_id"],
                "subscription": {"id": "sub-A"},
                "tick": {"symbol": "R_50", "quote": 1.0, "epoch": 1},
            },
        ),
    )
    sub_id = await sub_task
    assert sub_id == "sub-A"
    assert "sub-A" in ws._subscription_ids
    assert len(ws._subscriptions) == 1

    # Now simulate a reconnect — replay all subscriptions.
    stub.send_text.reset_mock()

    resubscribe_task = asyncio.create_task(ws._resubscribe_on_reconnect())
    # Drive the loop until the first send_text lands.
    for _ in range(5):
        await asyncio.sleep(0)
        if stub.send_text.await_count >= 1:
            break
    authorize_frame = _extract_sent_payload(stub, 0)
    assert "authorize" in authorize_frame
    ws._intercept_handler(
        msgspec.json.encode(
            {"msg_type": "authorize", "req_id": authorize_frame["req_id"]},
        ),
    )
    # Let _resend send the replay subscription.
    for _ in range(5):
        await asyncio.sleep(0)
        if stub.send_text.await_count >= 2:
            break
    resub_frame = _extract_sent_payload(stub)
    assert resub_frame["ticks"] == "R_50"
    assert resub_frame["subscribe"] == 1
    ws._intercept_handler(
        msgspec.json.encode(
            {
                "msg_type": "tick",
                "req_id": resub_frame["req_id"],
                "subscription": {"id": "sub-A"},
                "tick": {"symbol": "R_50", "quote": 2.0, "epoch": 2},
            },
        ),
    )
    await resubscribe_task


@pytest.mark.asyncio
async def test_streaming_frames_after_subscribe_reach_handler() -> None:
    loop = asyncio.get_event_loop()
    ws = DerivWebSocketClient(
        clock=None,  # type: ignore[arg-type]
        credentials=DerivCredentials(app_id="1001", auth_token=None),
        loop=loop,
    )
    frames: list[dict] = []
    ws.set_handler(frames.append)
    stub = _install_stub_transport(ws)

    sub_task = asyncio.create_task(ws.subscribe({"ticks": "R_100"}))
    await asyncio.sleep(0)
    req_id = _extract_sent_payload(stub)["req_id"]
    ws._intercept_handler(
        msgspec.json.encode(
            {
                "msg_type": "tick",
                "req_id": req_id,
                "subscription": {"id": "sub-B"},
                "tick": {"symbol": "R_100", "quote": 500.0, "epoch": 1},
            },
        ),
    )
    await sub_task

    # Additional streaming frames must still be forwarded.
    for epoch, quote in [(2, 501.5), (3, 502.0)]:
        ws._intercept_handler(
            msgspec.json.encode(
                {
                    "msg_type": "tick",
                    "tick": {"symbol": "R_100", "quote": quote, "epoch": epoch},
                },
            ),
        )

    # Three frames total: the initial subscribe response + two pushes.
    assert len(frames) == 3
    assert [f["tick"]["epoch"] for f in frames] == [1, 2, 3]


@pytest.mark.asyncio
async def test_send_times_out_when_no_response() -> None:
    loop = asyncio.get_event_loop()
    ws = DerivWebSocketClient(
        clock=None,  # type: ignore[arg-type]
        credentials=DerivCredentials(app_id="1001", auth_token=None),
        loop=loop,
    )
    ws.set_handler(lambda _: None)
    _install_stub_transport(ws)

    with pytest.raises(TimeoutError):
        await ws.send({"slow": 1}, timeout=0.05)
    # Future should have been popped from _pending.
    assert ws._pending == {}


@pytest.mark.asyncio
async def test_forget_removes_subscription_id() -> None:
    loop = asyncio.get_event_loop()
    ws = DerivWebSocketClient(
        clock=None,  # type: ignore[arg-type]
        credentials=DerivCredentials(app_id="1001", auth_token=None),
        loop=loop,
    )
    ws.set_handler(lambda _: None)
    stub = _install_stub_transport(ws)
    ws._subscription_ids.add("sub-C")

    forget_task = asyncio.create_task(ws.forget("sub-C"))
    await asyncio.sleep(0)
    frame = _extract_sent_payload(stub)
    assert frame["forget"] == "sub-C"
    ws._intercept_handler(
        msgspec.json.encode({"msg_type": "forget", "req_id": frame["req_id"]}),
    )
    await forget_task

    assert "sub-C" not in ws._subscription_ids


# ---------------------------------------------------------------------------
# Auto-reauthorize on session expiry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_expiry_triggers_reauth_and_retry() -> None:
    """
    First response: AuthorizationRequired. Client must transparently
    re-authorize and retry the original request, surfacing the second
    response to the caller.
    """
    loop = asyncio.get_event_loop()
    ws = DerivWebSocketClient(
        clock=None,  # type: ignore[arg-type]
        credentials=DerivCredentials(app_id="1001", auth_token="tok"),
        loop=loop,
    )
    ws.set_handler(lambda _: None)
    stub = _install_stub_transport(ws)

    send_task = asyncio.create_task(ws.send({"balance": 1}))
    await asyncio.sleep(0)
    first_req_id = _extract_sent_payload(stub)["req_id"]

    ws._intercept_handler(
        msgspec.json.encode(
            {
                "msg_type": "balance",
                "req_id": first_req_id,
                "error": {"code": "AuthorizationRequired", "message": "Please log in."},
            }
        ),
    )
    for _ in range(5):
        await asyncio.sleep(0)
        if stub.send_text.await_count >= 2:
            break

    auth_payload = _extract_sent_payload(stub, 1)
    assert auth_payload["authorize"] == "tok"
    auth_req_id = auth_payload["req_id"]

    ws._intercept_handler(
        msgspec.json.encode(
            {
                "msg_type": "authorize",
                "req_id": auth_req_id,
                "authorize": {"loginid": "VRTC123"},
            }
        ),
    )
    for _ in range(5):
        await asyncio.sleep(0)
        if stub.send_text.await_count >= 3:
            break

    retry_payload = _extract_sent_payload(stub, 2)
    assert retry_payload["balance"] == 1
    retry_req_id = retry_payload["req_id"]

    ws._intercept_handler(
        msgspec.json.encode(
            {
                "msg_type": "balance",
                "req_id": retry_req_id,
                "balance": {"balance": 1234.56, "currency": "USD"},
            }
        ),
    )
    result = await send_task
    assert result["balance"]["balance"] == 1234.56


@pytest.mark.asyncio
async def test_session_expiry_returns_error_when_reauth_fails() -> None:
    """
    If the reauth itself fails, the original AuthorizationRequired error
    is surfaced to the caller (not a misleading retry).
    """
    loop = asyncio.get_event_loop()
    ws = DerivWebSocketClient(
        clock=None,  # type: ignore[arg-type]
        credentials=DerivCredentials(app_id="1001", auth_token="bad-token"),
        loop=loop,
    )
    ws.set_handler(lambda _: None)
    stub = _install_stub_transport(ws)

    send_task = asyncio.create_task(ws.send({"portfolio": 1}))
    await asyncio.sleep(0)
    first_id = _extract_sent_payload(stub)["req_id"]
    ws._intercept_handler(
        msgspec.json.encode(
            {
                "msg_type": "portfolio",
                "req_id": first_id,
                "error": {"code": "AuthorizationRequired", "message": "expired"},
            }
        ),
    )
    for _ in range(5):
        await asyncio.sleep(0)
        if stub.send_text.await_count >= 2:
            break

    auth_id = _extract_sent_payload(stub, 1)["req_id"]
    ws._intercept_handler(
        msgspec.json.encode(
            {
                "msg_type": "authorize",
                "req_id": auth_id,
                "error": {"code": "InvalidToken", "message": "bad"},
            }
        ),
    )

    result = await send_task
    assert result["error"]["code"] == "AuthorizationRequired"
    # Only the original send + one reauth attempt = 2 sends. No retry.
    assert stub.send_text.await_count == 2


@pytest.mark.asyncio
async def test_authorize_request_does_not_recurse_on_expiry_error() -> None:
    """
    If an authorize call itself returns AuthorizationRequired, the client
    must NOT loop — it surfaces the error once.
    """
    loop = asyncio.get_event_loop()
    ws = DerivWebSocketClient(
        clock=None,  # type: ignore[arg-type]
        credentials=DerivCredentials(app_id="1001", auth_token="tok"),
        loop=loop,
    )
    ws.set_handler(lambda _: None)
    stub = _install_stub_transport(ws)

    send_task = asyncio.create_task(ws.send({"authorize": "tok"}))
    await asyncio.sleep(0)
    auth_id = _extract_sent_payload(stub)["req_id"]
    ws._intercept_handler(
        msgspec.json.encode(
            {
                "msg_type": "authorize",
                "req_id": auth_id,
                "error": {"code": "AuthorizationRequired", "message": "expired"},
            }
        ),
    )
    result = await send_task
    assert result["error"]["code"] == "AuthorizationRequired"
    assert stub.send_text.await_count == 1


@pytest.mark.asyncio
async def test_session_expiry_skipped_for_unauthenticated_client() -> None:
    """
    Public-only clients (no auth_token) shouldn't try to reauthorize.
    """
    loop = asyncio.get_event_loop()
    ws = DerivWebSocketClient(
        clock=None,  # type: ignore[arg-type]
        credentials=DerivCredentials(app_id="1001", auth_token=None),
        loop=loop,
    )
    ws.set_handler(lambda _: None)
    stub = _install_stub_transport(ws)

    send_task = asyncio.create_task(ws.send({"balance": 1}))
    await asyncio.sleep(0)
    rid = _extract_sent_payload(stub)["req_id"]
    ws._intercept_handler(
        msgspec.json.encode(
            {
                "msg_type": "balance",
                "req_id": rid,
                "error": {"code": "AuthorizationRequired", "message": "no auth"},
            }
        ),
    )
    result = await send_task
    assert result["error"]["code"] == "AuthorizationRequired"
    assert stub.send_text.await_count == 1
