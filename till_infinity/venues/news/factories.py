"""How a node builds the news client."""

from __future__ import annotations

import asyncio
from typing import Any

from nautilus_trader.live.factories import LiveDataClientFactory
from nautilus_trader.model.identifiers import ClientId

from .client import NewsDataClient, NewsDataClientConfig

NEWS = "NEWS"


def client_configs(_venue: str) -> tuple[NewsDataClientConfig, None]:
    """What a node registers this feed with, and nothing for the order half.

    Default-constructed, and the venue name is unused: every setting is read
    from the environment by `sources/config.py`, and one store serves a whole
    node. The argument stays so `_registry.Venue` can call every kind alike.
    """
    return NewsDataClientConfig(), None


class NewsLiveDataClientFactory(LiveDataClientFactory):
    @staticmethod
    def create(
        loop: asyncio.AbstractEventLoop,
        name: str,
        config: NewsDataClientConfig,
        msgbus: Any,
        cache: Any,
        clock: Any,
    ) -> NewsDataClient:
        return NewsDataClient(
            loop=loop,
            client_id=ClientId(name or NEWS),
            msgbus=msgbus,
            cache=cache,
            clock=clock,
            config=config,
        )
