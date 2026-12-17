from __future__ import annotations

import asyncio
import contextlib
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

import orjson
from nautilus_trader.common.component import Logger
from nautilus_trader.common.enums import LogColor
from nautilus_trader.core.nautilus_pyo3 import (
    Quota,
    WebSocketClient,
    WebSocketClientError,
    WebSocketConfig,
)

from till_infinity.venues.deriv.common.constants import (
    DERIV_DEFAULT_HEARTBEAT_SECS,
    DERIV_RATE_ACCOUNT,
    DERIV_RATE_EXEMPT,
    DERIV_RATE_OTHER_PER_MIN,
    DERIV_RATE_TRADING,
)
from till_infinity.venues.deriv.common.errors import (
    DerivNoReplyError,
    DerivNotSentError,
    DerivRequestError,
)

UrlSource = str | Callable[[], Awaitable[str]]

_TRADING = "trading"
_ACCOUNT = "account"
_OTHER = "other"


def _rate_key(request: dict[str, Any]) -> list[str] | None:
    kind = next(iter(request), "")
    if kind in DERIV_RATE_EXEMPT:
        return None
    if kind in DERIV_RATE_TRADING[0]:
        return [_TRADING]
    if kind in DERIV_RATE_ACCOUNT[0] or (kind == "ticks_history" and _reaches_back(request)):
        return [_ACCOUNT]
    return [_OTHER]


def _reaches_back(request: dict[str, Any]) -> bool:
    """History starting or ending over 60 days ago is charged to the 30-a-minute bucket."""
    cutoff = time.time() - 60 * 86_400
    bounds = [request.get("start"), request.get("end")]
    return any(isinstance(b, (int, str)) and str(b).isdigit() and int(b) < cutoff for b in bounds)


#: Deriv refused subscriptions with SubscriptionLimitExceeded after 51 crash-restarts in a
#: row, and a refused or unanswered subscribe was dropped for good: the node then ran seven
#: hours with no ticks, bars or quotes. A refused or unanswered subscribe is asked again.
SUBSCRIBE_ATTEMPTS = 6
SUBSCRIBE_BACKOFF_SECS = 2.0
RETRY_CODES = frozenset({"SubscriptionLimitExceeded", "RateLimit"})
#: The venue's own word for a full socket, which `subscription_count` cannot see.
#: **Worth re-asking only where there is nowhere else to ask.** A caller holding
#: other sockets passes `retry_full=False` and moves instead: six attempts at a
#: doubling backoff is 62s of sends a stream against a socket that is already full.
LIMIT_CODE = "SubscriptionLimitExceeded"
#: The venue already holds this stream on this connection, typically from a request whose
#: reply came after its timeout. The stream is live; its id is learned from its frames.
HELD_CODE = "AlreadySubscribed"
#: A replayed stream lost or refused with one of these is asked again on this backoff,
#: jittered, until it opens or the socket is replaced. One request at a time, so the
#: retries stay a small share of the 220-a-minute bucket they draw on.
RESUBSCRIBE_CODES = RETRY_CODES | {"RequestTimeout"}
RESUBSCRIBE_BACKOFF_SECS = (2.0, 60.0)
RESUBSCRIBE_TIMEOUT_SECS = 10.0


class DerivWebSocketClient:
    """Deriv's JSON-RPC socket: `send` resolves on `req_id`, streams go to one handler.

    The URL is resolved on every connect, because a trading URL carries a
    single-use password. So the pyo3 client never reconnects by itself; a
    supervisor replaces it with a fresh URL and replays every live stream.
    """

    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        url: UrlSource,
        heartbeat_secs: float = DERIV_DEFAULT_HEARTBEAT_SECS,
        reconnect_delay_secs: tuple[float, float] = (1.0, 30.0),
        poll_secs: float = 0.25,
    ) -> None:
        self._loop = loop
        self._url = url
        self._log = Logger(type(self).__name__)
        self._heartbeat_secs = heartbeat_secs
        self._reconnect_delay = reconnect_delay_secs
        self._poll_secs = poll_secs

        self._handler: Callable[[dict[str, Any]], None] | None = None
        self._listeners: dict[str, list[Callable[[dict[str, Any]], None]]] = {}
        self._on_reconnect: Callable[[], Awaitable[None]] | None = None
        self._client: WebSocketClient | None = None
        self._safe_url = ""
        self._supervisor: asyncio.Task | None = None
        self._closing = False

        self._req_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}

        # Deriv issues a new subscription id on every connection, so callers hold
        # a local handle and the id it maps to is replaced on each replay.
        self._subscriptions: dict[str, dict[str, Any]] = {}
        self._subscription_ids: dict[str, str] = {}
        self._handles = 0
        self._at_capacity = False
        self._unplaced: set[str] = set()
        self._retrier: asyncio.Task | None = None

    @property
    def safe_url(self) -> str:
        """The endpoint without its query, which for a trading socket is a password."""
        return self._safe_url

    def is_connected(self) -> bool:
        return self._client is not None and self._client.is_active()

    def set_handler(self, handler: Callable[[dict[str, Any]], None]) -> None:
        self._handler = handler

    def set_reconnect_handler(self, handler: Callable[[], Awaitable[None]]) -> None:
        """Awaited after every reconnect, once streams are replayed: the place to reconcile."""
        self._on_reconnect = handler

    async def connect(self) -> None:
        if self._handler is None:
            raise RuntimeError("DerivWebSocketClient has no handler; call set_handler first")
        self._closing = False
        await self._open()
        await self._replay_subscriptions()
        if self._supervisor is None or self._supervisor.done():
            self._supervisor = self._loop.create_task(self._supervise())

    async def disconnect(self) -> None:
        self._closing = True
        self._stop_retrying()
        if self._supervisor is not None:
            self._supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._supervisor
            self._supervisor = None
        await self._close_transport()
        self._log.info(f"Disconnected from {self._safe_url}", LogColor.BLUE)

    # -- RPC ---------------------------------------------------------------

    async def call(self, request: dict[str, Any], *, timeout: float = 10.0) -> Any:
        """`send`, returning the reply's own field and raising `DerivRequestError` on refusal."""
        resp = await self.send(request, timeout=timeout)
        msg_type = resp.get("msg_type") or next(iter(request))
        if resp.get("error"):
            raise DerivRequestError(msg_type, resp["error"])
        return resp.get(msg_type)

    async def server_time(self) -> int:
        """Deriv's clock, in epoch seconds."""
        return int(await self.call({"time": 1}))

    async def send(self, request: dict[str, Any], *, timeout: float = 10.0) -> dict[str, Any]:
        """Send and await the reply carrying the same `req_id`.

        Raises `DerivNotSentError` if the request never left, and `DerivNoReplyError` if it
        did and nothing came back, which for a `buy` means the outcome is unknown.
        """
        client = self._client
        if client is None or not client.is_active():
            raise DerivNotSentError("Deriv socket is not connected")
        payload = {k: v for k, v in request.items() if k != "req_id"}
        self._req_id += 1
        req_id = self._req_id
        payload["req_id"] = req_id
        future: asyncio.Future[dict[str, Any]] = self._loop.create_future()
        self._pending[req_id] = future
        try:
            await client.send_text(orjson.dumps(payload), keys=_rate_key(payload))
        except WebSocketClientError as e:
            self._pending.pop(req_id, None)
            raise DerivNotSentError(str(e)) from e
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError as e:
            raise DerivNoReplyError(f"no reply to {next(iter(request))} (req_id={req_id})") from e
        finally:
            self._pending.pop(req_id, None)

    async def subscribe(
        self, request: dict[str, Any], *, timeout: float = 10.0, retry_full: bool = True
    ) -> str | None:
        """Open a stream; a handle for `forget`, stable across reconnects, or None on error.

        `retry_full` is for a caller with another socket to try: it declines the
        backoff on `LIMIT_CODE`, which this connection cannot clear by waiting.
        """
        retryable = RETRY_CODES if retry_full else RETRY_CODES - {LIMIT_CODE}
        payload = {k: v for k, v in request.items() if k != "req_id"}
        payload["subscribe"] = 1
        for attempt in range(1, SUBSCRIBE_ATTEMPTS + 1):
            try:
                resp = await self.send(payload, timeout=timeout)
            except (DerivNoReplyError, DerivNotSentError) as e:
                if attempt == SUBSCRIBE_ATTEMPTS:
                    raise
                self._log.warning(f"Subscribe {payload} lost ({e}); attempt {attempt}")
            else:
                code = (resp.get("error") or {}).get("code")
                if code not in retryable or attempt == SUBSCRIBE_ATTEMPTS:
                    break
                self._log.warning(f"Subscribe {payload} refused ({code}); attempt {attempt}")
            await asyncio.sleep(SUBSCRIBE_BACKOFF_SECS * 2 ** (attempt - 1))
        code = (resp.get("error") or {}).get("code")
        if code == HELD_CODE:
            self._handles += 1
            handle = f"sub-{self._handles}"
            self._subscriptions[handle] = payload
            return handle
        if resp.get("error"):
            if code == LIMIT_CODE:
                self._at_capacity = True
            self._log.error(f"Subscribe error for {payload}: {resp['error']}")
            return None
        sub_id = (resp.get("subscription") or {}).get("id")
        if not sub_id:
            return None
        self._handles += 1
        handle = f"sub-{self._handles}"
        self._subscriptions[handle] = payload
        self._subscription_ids[handle] = sub_id
        # The reply is the stream's first frame. It is delivered after this
        # returns, so the caller has stored the handle that `handle_of` maps it to.
        self._loop.call_soon(self._dispatch, resp)
        return handle

    @property
    def subscription_count(self) -> int:
        return len(self._subscriptions)

    @property
    def at_capacity(self) -> bool:
        """Whether the venue has refused a stream on this connection for want of room.

        **The streams placed cannot tell you this.** `subscription_count` counts what
        this socket got, and a refusal is not recorded anywhere, so a cap lower than
        `PER_SOCKET` - a guess - leaves the count short of full for good.
        """
        return self._at_capacity

    @property
    def live_handles(self) -> frozenset[str]:
        return frozenset(self._subscriptions)

    def handle_of(self, frame: dict[str, Any]) -> str | None:
        """The handle whose stream a frame belongs to, on the current connection."""
        sub_id = (frame.get("subscription") or {}).get("id")
        if sub_id is None:
            return None
        for handle, current in self._subscription_ids.items():
            if current == sub_id:
                return handle
        return None

    async def resubscribe(self, handle: str) -> None:
        """Ask again for a stream gone silent, dropping the venue's copy first so the new
        request is not refused as already held."""
        if handle not in self._subscriptions:
            return
        sub_id = self._subscription_ids.pop(handle, None)
        if sub_id is not None and self.is_connected():
            with contextlib.suppress(DerivNoReplyError, DerivNotSentError):
                await self.send({"forget": sub_id})
        if await self._place(handle) is False:
            self._unplaced.add(handle)
            self._start_retrying()

    async def forget(self, handle: str) -> None:
        """Close the stream behind `handle` and stop replaying it on reconnect."""
        self._subscriptions.pop(handle, None)
        self._unplaced.discard(handle)
        # Dropping a stream gives the socket room again, so the venue's "full" lapses.
        self._at_capacity = False
        sub_id = self._subscription_ids.pop(handle, None)
        if sub_id is None or not self.is_connected():
            return
        try:
            await self.send({"forget": sub_id})
        except Exception as e:
            self._log.debug(f"forget error: {e}")

    async def forget_all(self, stream_type: str) -> None:
        for handle, payload in list(self._subscriptions.items()):
            if stream_type in payload or (stream_type == "candles" and "ticks_history" in payload):
                self._subscriptions.pop(handle, None)
                self._subscription_ids.pop(handle, None)
        if not self.is_connected():
            return
        try:
            await self.send({"forget_all": stream_type})
        except Exception as e:
            self._log.debug(f"forget_all error: {e}")

    # -- Connection --------------------------------------------------------

    async def _resolve_url(self) -> str:
        return self._url if isinstance(self._url, str) else await self._url()

    async def _open(self) -> None:
        # A new connection holds no streams, so the venue has room for it again;
        # the replay that follows re-earns the refusal if it is still full.
        self._at_capacity = False
        url = await self._resolve_url()
        self._safe_url = url.partition("?")[0]
        config = WebSocketConfig(
            url=url,
            headers=[],
            heartbeat=int(self._heartbeat_secs),
            heartbeat_msg=orjson.dumps({"ping": 1}).decode(),
            reconnect_max_attempts=0,
        )
        try:
            self._client = await WebSocketClient.connect(
                loop_=self._loop,
                config=config,
                handler=self._intercept_handler,
                keyed_quotas=[
                    (_TRADING, Quota.rate_per_minute(DERIV_RATE_TRADING[1])),
                    (_ACCOUNT, Quota.rate_per_minute(DERIV_RATE_ACCOUNT[1])),
                    (_OTHER, Quota.rate_per_minute(DERIV_RATE_OTHER_PER_MIN)),
                ],
            )
        except Exception as e:
            # The trading URL carries a one-time password, unused if this failed;
            # the transport's message can quote it, and every caller logs it.
            query = url.partition("?")[2]
            message = str(e).replace(url, self._safe_url)
            if query:
                message = message.replace(query, "<otp>")
            raise ConnectionError(
                f"Deriv socket did not open at {self._safe_url}: {message}"
            ) from None
        self._log.info(f"Connected to {self._safe_url}", LogColor.BLUE)

    async def _close_transport(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                await client.disconnect()
            except WebSocketClientError as e:
                self._log.error(str(e))
        self._fail_pending()

    def _fail_pending(self) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(DerivNoReplyError("socket closed before the reply"))
        self._pending.clear()

    async def _supervise(self) -> None:
        delay = self._reconnect_delay[0]
        while not self._closing:
            await asyncio.sleep(self._poll_secs)
            client = self._client
            if client is not None and not client.is_closed():
                continue
            self._log.warning(f"Deriv socket closed; reconnecting to {self._safe_url}")
            self._stop_retrying()
            self._client = None
            self._fail_pending()
            try:
                await self._open()
            except Exception as e:
                self._log.error(f"Reconnect failed, retrying in {delay:.0f}s: {e}")
                await asyncio.sleep(delay)
                delay = min(delay * 2, self._reconnect_delay[1])
                continue
            delay = self._reconnect_delay[0]
            await self._replay_subscriptions()
            if self._on_reconnect is not None:
                try:
                    await self._on_reconnect()
                except Exception as e:
                    self._log.exception("Reconnect handler failed", e)

    async def _replay_subscriptions(self) -> None:
        self._stop_retrying()
        self._subscription_ids.clear()
        for handle in list(self._subscriptions):
            if await self._place(handle) is False:
                self._unplaced.add(handle)
        if self._unplaced:
            self._start_retrying()

    async def _place(self, handle: str) -> bool | None:
        """Subscribe `handle` on this connection: True placed or held by the venue,
        False worth asking again, None refused for good."""
        payload = self._subscriptions.get(handle)
        if payload is None:
            return True
        try:
            resp = await self.send(payload, timeout=RESUBSCRIBE_TIMEOUT_SECS)
        except (DerivNoReplyError, DerivNotSentError) as e:
            self._log.warning(f"Resubscribe lost for {payload}: {type(e).__name__}: {e}")
            return False
        error = resp.get("error") or {}
        if error.get("code") == HELD_CODE:
            return True
        sub_id = (resp.get("subscription") or {}).get("id")
        if error or not sub_id:
            if error.get("code") in RESUBSCRIBE_CODES:
                self._log.warning(f"Resubscribe refused for {payload}: {error}")
                return False
            self._log.error(f"Resubscribe refused for {payload}: {error or 'no subscription'}")
            return None
        if handle in self._subscriptions:
            self._subscription_ids[handle] = sub_id
            self._dispatch(resp)
        return True

    def _start_retrying(self) -> None:
        if self._retrier is None or self._retrier.done():
            self._retrier = self._loop.create_task(self._retry_unplaced())

    def _stop_retrying(self) -> None:
        if self._retrier is not None:
            self._retrier.cancel()
            self._retrier = None
        self._unplaced.clear()

    async def _retry_unplaced(self) -> None:
        delay, cap = RESUBSCRIBE_BACKOFF_SECS
        while self._unplaced:
            await asyncio.sleep(delay * random.uniform(0.5, 1.0))
            for handle in list(self._unplaced):
                if handle in self._unplaced and await self._place(handle) is not False:
                    self._unplaced.discard(handle)
            delay = min(delay * 2, cap)

    def _adopt(self, msg: dict[str, Any]) -> None:
        """Map a frame from a stream the venue holds but this side has no id for - a
        reply that came after its timeout, or `HELD_CODE` - back to its handle."""
        sub_id = (msg.get("subscription") or {}).get("id")
        if not sub_id or len(self._subscription_ids) == len(self._subscriptions):
            return
        if sub_id in self._subscription_ids.values():
            return
        echo = {k: v for k, v in (msg.get("echo_req") or {}).items() if k != "req_id"}
        for handle, payload in self._subscriptions.items():
            if handle not in self._subscription_ids and payload == echo:
                self._subscription_ids[handle] = sub_id
                self._unplaced.discard(handle)
                return

    def _intercept_handler(self, raw: bytes) -> None:
        try:
            msg = orjson.loads(raw)
        except Exception as e:
            self._log.exception(f"Failed to decode Deriv frame: {raw[:200]!r}", e)
            return
        if not isinstance(msg, dict):
            return
        future = (
            self._pending.pop(msg.get("req_id"), None)
            if isinstance(msg.get("req_id"), int)
            else None
        )
        if future is not None:
            if not future.done():
                future.set_result(msg)
            return
        self._adopt(msg)
        self._dispatch(msg)

    def _dispatch(self, msg: dict[str, Any]) -> None:
        """Stream frames only: a reply belongs to whoever awaited it."""
        receivers = [self._handler] if self._handler is not None else []
        receivers += self._listeners.get(msg.get("msg_type") or "", [])
        for receiver in receivers:
            try:
                receiver(msg)
            except Exception as e:
                self._log.exception(f"Deriv handler raised on {msg.get('msg_type')}", e)

    def add_listener(self, msg_type: str, listener: Callable[[dict[str, Any]], None]) -> None:
        """Also deliver stream frames of `msg_type` to `listener`, after the handler."""
        self._listeners.setdefault(msg_type, []).append(listener)

    def remove_listener(self, msg_type: str, listener: Callable[[dict[str, Any]], None]) -> None:
        with contextlib.suppress(KeyError, ValueError):
            self._listeners[msg_type].remove(listener)
