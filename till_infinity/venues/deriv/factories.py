from __future__ import annotations

import asyncio
from functools import lru_cache

from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.config import InstrumentProviderConfig
from nautilus_trader.live.factories import LiveDataClientFactory, LiveExecClientFactory

from till_infinity.venues.deriv.common.credentials import (
    DerivCredentials,
    load_app_id,
    load_auth_token,
)
from till_infinity.venues.deriv.config import DerivDataClientConfig, DerivExecClientConfig
from till_infinity.venues.deriv.data import DerivDataClient
from till_infinity.venues.deriv.execution import DerivExecutionClient
from till_infinity.venues.deriv.http.client import DerivHttpClient
from till_infinity.venues.deriv.providers import DerivInstrumentProvider


def _build_credentials(
    app_id: str | None,
    api_token: str | None,
    oauth_token: str | None,
) -> DerivCredentials:
    return DerivCredentials(
        app_id=load_app_id(app_id),
        auth_token=load_auth_token(oauth_token=oauth_token, api_token=api_token),
    )


@lru_cache(maxsize=4)
def _get_http_client(
    app_id: str,
    auth_token: str | None,
    base_url: str,
    timeout_secs: float,
) -> DerivHttpClient:
    creds = DerivCredentials(app_id=app_id, auth_token=auth_token)
    return DerivHttpClient(creds, base_url=base_url, timeout_secs=timeout_secs)


@lru_cache(maxsize=4)
def _get_provider_for(
    product_type: str,
    symbol_filter: tuple[str, ...],
    config: InstrumentProviderConfig,  # noqa: ARG001 - an lru_cache key member, unused in the body by design
) -> tuple[str, str]:
    """
    Return a tuple used as a cache key; actual provider objects are created
    per-client because they reference the per-client WS socket.
    """
    return product_type, ",".join(symbol_filter)


def dispose_cached_clients() -> None:
    """
    Drop process-wide client/provider caches. Call this when tearing down a
    ``TradingNode`` that may be reconstructed in the same process with
    different credentials.
    """
    _get_http_client.cache_clear()
    _get_provider_for.cache_clear()


class DerivLiveDataClientFactory(LiveDataClientFactory):
    @staticmethod
    def create(  # type: ignore[override]
        loop: asyncio.AbstractEventLoop,
        name: str,
        config: DerivDataClientConfig,
        msgbus: MessageBus,
        cache: Cache,
        clock: LiveClock,
    ) -> DerivDataClient:
        # Import locally to avoid a hard import cycle at module load time.
        from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient

        credentials = _build_credentials(config.app_id, config.api_token, config.oauth_token)
        ws_client = DerivWebSocketClient(
            clock=clock,
            credentials=credentials,
            loop=loop,
            base_url=config.base_url_ws,
            heartbeat_secs=config.ws_heartbeat_secs,
        )
        provider = DerivInstrumentProvider(
            ws_client=ws_client,
            clock=clock,
            config=config.instrument_provider,
            product_type=config.instrument_provider.product_type,
            symbol_filter=config.instrument_provider.symbol_filter,
        )
        return DerivDataClient(
            loop=loop,
            ws_client=ws_client,
            msgbus=msgbus,
            cache=cache,
            clock=clock,
            instrument_provider=provider,
            config=config,
            name=name,
        )


class DerivLiveExecClientFactory(LiveExecClientFactory):
    @staticmethod
    def create(  # type: ignore[override]
        loop: asyncio.AbstractEventLoop,
        name: str,
        config: DerivExecClientConfig,
        msgbus: MessageBus,
        cache: Cache,
        clock: LiveClock,
    ) -> DerivExecutionClient:
        from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient

        credentials = _build_credentials(config.app_id, config.api_token, config.oauth_token)
        # Separate WS from the data client — Deriv allows 5 concurrent sockets
        # per user and splitting them avoids handler cross-talk (the data
        # client wants tick/ohlc frames; the exec client wants
        # proposal_open_contract / transaction frames).
        ws_client = DerivWebSocketClient(
            clock=clock,
            credentials=credentials,
            loop=loop,
            base_url=config.base_url_ws,
            heartbeat_secs=config.ws_heartbeat_secs,
        )
        provider = DerivInstrumentProvider(
            ws_client=ws_client,
            clock=clock,
            config=config.instrument_provider,
            product_type=config.instrument_provider.product_type,
            symbol_filter=config.instrument_provider.symbol_filter,
        )
        return DerivExecutionClient(
            loop=loop,
            ws_client=ws_client,
            msgbus=msgbus,
            cache=cache,
            clock=clock,
            instrument_provider=provider,
            config=config,
            name=name,
        )
