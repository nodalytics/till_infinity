from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from weakref import WeakSet

import orjson
from nautilus_trader.common.component import LiveClock, Logger
from nautilus_trader.common.enums import LogColor
from nautilus_trader.core.nautilus_pyo3 import (
    WebSocketClient,
    WebSocketClientError,
    WebSocketConfig,
)

from till_infinity.venues.deriv.common.constants import (
    DERIV_DEFAULT_HEARTBEAT_SECS,
    DERIV_WS_LEGACY,
)
from till_infinity.venues.deriv.common.credentials import DerivCredentials


class DerivWebSocketClient:
    """
    Authenticated Deriv WebSocket client built on
    ``nautilus_trader.core.nautilus_pyo3.WebSocketClient``.

    Deriv's API is JSON-RPC style: every outbound request carries a
    ``req_id`` and the matching response shares that id. Subscription streams
    then push additional frames with the same ``req_id``. This client keeps
    per-request futures to turn ``send()`` into a coroutine while still
    forwarding streaming frames to the consumer-supplied handler.

    Auth modes:
      * Legacy token — connect to ``?app_id=...`` then send ``authorize``.
      * OTP URL — obtain a pre-authenticated URL from REST and connect to it.
      * Public only — no token; only unauthenticated calls succeed.
    """

    def __init__(
        self,
        *,
        clock: LiveClock,
        credentials: DerivCredentials,
        loop: asyncio.AbstractEventLoop,
        base_url: str | None = None,
        otp_url: str | None = None,
        heartbeat_secs: float = DERIV_DEFAULT_HEARTBEAT_SECS,
        handler_reconnect: Callable[..., Awaitable[None]] | None = None,
    ) -> None:
        self._clock = clock
        self._credentials = credentials
        self._loop = loop
        self._log = Logger(type(self).__name__)

        self._handler: Callable[[dict[str, Any]], None] | None = None
        self._handler_reconnect = handler_reconnect

        self._otp_url = otp_url
        base = base_url or DERIV_WS_LEGACY
        if otp_url is None:
            # Legacy connection requires app_id on the URL.
            sep = "&" if "?" in base else "?"
            base = f"{base}{sep}app_id={credentials.app_id}"
        self._base_url = otp_url or base

        self._heartbeat_secs = heartbeat_secs
        self._client: WebSocketClient | None = None
        self._tasks: WeakSet[asyncio.Task] = WeakSet()

        self._req_id: int = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}

        # Subscriptions to replay on reconnect. Keyed by req_id of the
        # original subscribe — we re-send the same payload (minus req_id) with
        # a fresh id on every reconnect.
        self._subscriptions: list[dict[str, Any]] = []
        self._subscription_ids: set[str] = set()

        # Re-entrancy guard for auto-reauth — prevents an authorize that
        # itself returns AuthorizationRequired from looping forever.
        self._reauth_in_progress: bool = False

    @property
    def url(self) -> str:
        return self._base_url

    @property
    def safe_url(self) -> str:
        """
        The endpoint with its query string removed, for anything that writes it
        down. **A one-time-password URL carries its token in the query**, and
        the journal outlives the token's single use.
        """
        base, _, _ = self._base_url.partition("?")
        return base

    @property
    def credentials(self) -> DerivCredentials:
        return self._credentials

    def is_connected(self) -> bool:
        return self._client is not None and self._client.is_active()

    def set_handler(self, handler: Callable[[dict[str, Any]], None]) -> None:
        """
        Install the streaming-frame handler. Must be called before
        ``connect()`` — the pyo3 ``WebSocketClient`` binds the handler at
        connect time and cannot be swapped out afterwards.
        """
        if self._client is not None:
            raise RuntimeError("Cannot replace handler after connect()")
        self._handler = handler

    async def connect(self) -> None:
        if self._handler is None:
            raise RuntimeError(
                "DerivWebSocketClient has no handler; call set_handler(...) before connect()",
            )
        self._log.debug(f"Connecting to {self.safe_url}")

        config = WebSocketConfig(
            url=self._base_url,
            handler=self._intercept_handler,
            heartbeat=int(self._heartbeat_secs),
            headers=[],
        )
        self._client = await WebSocketClient.connect(
            config=config,
            post_reconnection=self._post_reconnect,
        )
        self._log.info(f"Connected to {self.safe_url}", LogColor.BLUE)

        # Authorize on legacy-token connections. OTP URLs are pre-authed.
        if self._otp_url is None and self._credentials.auth_token:
            resp = await self.send({"authorize": self._credentials.auth_token})
            if resp.get("error"):
                err = resp["error"]
                raise ConnectionError(f"Deriv auth failed: {err.get('message', err)}")
            self._log.info("Authorized (legacy token)", LogColor.BLUE)

        # Replay any subscriptions queued before connect.
        for sub in list(self._subscriptions):
            await self._resend(sub)

    def _post_reconnect(self) -> None:
        self._log.warning(f"Reconnected to {self.safe_url}")
        task = self._loop.create_task(self._resubscribe_on_reconnect())
        self._tasks.add(task)
        if self._handler_reconnect:
            self._tasks.add(self._loop.create_task(self._handler_reconnect()))

    async def _resubscribe_on_reconnect(self) -> None:
        if self._otp_url is None and self._credentials.auth_token:
            try:
                await self.send({"authorize": self._credentials.auth_token})
            except Exception as e:
                self._log.error(f"Re-authorize after reconnect failed: {e}")
        for sub in list(self._subscriptions):
            await self._resend(sub)

    async def disconnect(self) -> None:
        if self._client is None:
            return
        self._log.debug("Disconnecting...")
        try:
            await self._client.disconnect()
        except WebSocketClientError as e:
            self._log.error(str(e))
        self._client = None

        for fut in self._pending.values():
            if not fut.done():
                fut.cancel()
        self._pending.clear()
        self._subscription_ids.clear()
        self._log.info(f"Disconnected from {self.safe_url}", LogColor.BLUE)

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    # -- RPC ---------------------------------------------------------------

    async def send(self, request: dict[str, Any], *, timeout: float = 10.0) -> dict[str, Any]:
        """
        Send a JSON-RPC request and await the matched response.

        A fresh ``req_id`` is injected into ``request``; any caller-supplied
        ``req_id`` is overwritten.

        Auto-reauthorize: when the response carries
        ``error.code == "AuthorizationRequired"`` (Deriv's signal that the
        WS session has expired — happens roughly every 30 minutes on
        long-lived connections) the client transparently re-issues
        ``{"authorize": token}`` and retries the original request once
        before surfacing the error. The retry is gated on:
          * the connection actually having an auth_token,
          * the original request not being an ``authorize`` (no loops),
          * no other reauth in flight (avoids reentry on parallel calls).
        """
        resp = await self._send_once(request, timeout=timeout)
        if not self._is_session_expired(resp, request):
            return resp

        # Session expired mid-flight. Re-authorize and retry once.
        self._log.warning(
            "Deriv session expired (AuthorizationRequired); re-authorizing and retrying",
        )
        self._reauth_in_progress = True
        try:
            reauth = await self._send_once(
                {"authorize": self._credentials.auth_token},
                timeout=timeout,
            )
        finally:
            self._reauth_in_progress = False

        if isinstance(reauth, dict) and reauth.get("error"):
            self._log.error(f"Re-authorize failed: {reauth['error']}")
            return resp  # propagate the original AuthorizationRequired

        return await self._send_once(request, timeout=timeout)

    async def _send_once(
        self,
        request: dict[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        """
        Send one request and wait for the matching response. No retries —
        the auto-reauth logic in :meth:`send` is the only retry path.
        """
        if self._client is None:
            raise ConnectionError("WebSocket not connected")

        payload = dict(request)
        req_id = self._next_id()
        payload["req_id"] = req_id

        future: asyncio.Future[dict[str, Any]] = self._loop.create_future()
        self._pending[req_id] = future

        try:
            await self._client.send_text(orjson.dumps(payload))
        except WebSocketClientError as e:
            self._pending.pop(req_id, None)
            raise ConnectionError(str(e)) from e

        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise TimeoutError(f"Deriv request timed out (req_id={req_id})") from exc

    def _is_session_expired(
        self,
        resp: dict[str, Any],
        request: dict[str, Any],
    ) -> bool:
        """
        Return True iff ``resp`` indicates Deriv's WS session has expired
        AND it would be safe to re-authorize and retry.
        """
        if not isinstance(resp, dict):
            return False
        err = resp.get("error")
        if not isinstance(err, dict) or err.get("code") != "AuthorizationRequired":
            return False
        if "authorize" in request:
            return False  # never recurse on authorize
        if self._reauth_in_progress:
            return False  # already retrying
        return self._credentials.auth_token is not None

    async def subscribe(self, request: dict[str, Any], *, timeout: float = 10.0) -> str | None:
        """
        Send a streaming subscribe request. Returns the ``subscription.id``
        Deriv assigns to the stream (use ``forget()`` with it to tear down).
        """
        payload = dict(request)
        payload["subscribe"] = 1
        resp = await self.send(payload, timeout=timeout)
        if resp.get("error"):
            self._log.error(f"Subscribe error: {resp['error']}")
            return None

        sub_id = resp.get("subscription", {}).get("id")
        if sub_id:
            self._subscription_ids.add(sub_id)
            # Store the original request (minus req_id) so we can replay on reconnect.
            replay = dict(request)
            replay["subscribe"] = 1
            replay.pop("req_id", None)
            self._subscriptions.append(replay)
        return sub_id

    async def forget(self, subscription_id: str) -> None:
        if self._client is None:
            return
        try:
            await self.send({"forget": subscription_id})
        except Exception as e:
            self._log.debug(f"forget error: {e}")
        self._subscription_ids.discard(subscription_id)

    async def forget_all(self, stream_type: str) -> None:
        if self._client is None:
            return
        try:
            await self.send({"forget_all": stream_type})
        except Exception as e:
            self._log.debug(f"forget_all error: {e}")

    # -- Internals ---------------------------------------------------------

    async def _resend(self, payload: dict[str, Any]) -> None:
        """
        Replay a previously-acknowledged subscribe after reconnect. A fresh
        ``req_id`` is injected and the response future is handled internally
        — the consumer's handler will receive the streaming frames.
        """
        try:
            await self.send(payload)
        except Exception as e:
            self._log.error(f"Resubscribe failed: {e}")

    def _intercept_handler(self, raw: bytes) -> None:
        try:
            msg = orjson.loads(raw)
        except Exception as e:
            self._log.exception(f"Failed to decode Deriv frame: {raw!r}", e)
            return
        if not isinstance(msg, dict):
            return

        req_id = msg.get("req_id")
        if isinstance(req_id, int):
            future = self._pending.pop(req_id, None)
            if future is not None and not future.done():
                future.set_result(msg)

        if self._handler is not None:
            try:
                self._handler(msg)
            except Exception as e:
                self._log.exception(f"Deriv handler raised: {e}", e)
