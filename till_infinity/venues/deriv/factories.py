from __future__ import annotations

import asyncio

from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.live.factories import LiveDataClientFactory, LiveExecClientFactory

from till_infinity.venues.deriv.common.credentials import DerivCredentials
from till_infinity.venues.deriv.config import DerivDataClientConfig, DerivExecClientConfig
from till_infinity.venues.deriv.data import DerivDataClient
from till_infinity.venues.deriv.execution import DerivExecutionClient
from till_infinity.venues.deriv.http.client import DerivHttpClient
from till_infinity.venues.deriv.providers import DerivInstrumentProvider
from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient
from till_infinity.venues.deriv.websocket.pool import DerivSocketPool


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
        # Market data can need more than Deriv's 50 streams a connection; the pool opens
        # another socket when one is full.
        ws_client = DerivSocketPool(
            lambda: DerivWebSocketClient(
                loop=loop,
                url=config.base_url_ws,
                heartbeat_secs=config.ws_heartbeat_secs,
            )
        )
        provider = DerivInstrumentProvider(
            ws_client=ws_client,
            venue=config.venue,
            config=config.instrument_provider,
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
        credentials = DerivCredentials.resolve(
            oauth_token=config.oauth_token,
            api_token=config.api_token,
            app_id=config.app_id,
            account_id=config.account_id,
        )
        http = DerivHttpClient(
            credentials,
            base_url=config.base_url_http,
            timeout_secs=config.http_timeout_secs,
        )

        async def trading_url() -> str:
            return await http.trading_url(demo=config.demo)

        ws_client = DerivWebSocketClient(
            loop=loop,
            url=trading_url,
            heartbeat_secs=config.ws_heartbeat_secs,
        )
        provider = DerivInstrumentProvider(
            ws_client=ws_client,
            venue=config.venue,
            config=config.instrument_provider,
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
