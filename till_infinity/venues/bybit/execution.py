"""Nautilus's Bybit execution client, able to close a spot holding."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from nautilus_trader.adapters.bybit.config import BybitExecClientConfig, _resolve_environment
from nautilus_trader.adapters.bybit.constants import BYBIT_ALL_PRODUCTS
from nautilus_trader.adapters.bybit.execution import BybitExecutionClient
from nautilus_trader.adapters.bybit.factories import (
    BybitLiveExecClientFactory,
    get_cached_bybit_http_client,
    get_cached_bybit_instrument_provider,
)
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.core import nautilus_pyo3
from nautilus_trader.core.nautilus_pyo3 import BybitProductType


class _Unreduced:
    """An order read through, with `is_reduce_only` False."""

    is_reduce_only = False

    def __init__(self, order: Any) -> None:
        self._order = order

    def __getattr__(self, name: str) -> Any:
        return getattr(self._order, name)


def spot(order: Any) -> bool:
    return (
        nautilus_pyo3.bybit_product_type_from_symbol(order.instrument_id.symbol.value)
        == BybitProductType.SPOT
    )


class SpotClosingBybitExecutionClient(BybitExecutionClient):
    """Sends a reduce-only spot order as a plain one.

    The adapter denies `UNSUPPORTED_REDUCE_ONLY_SPOT`, which refuses every stop and
    every `close_position` on spot. The cached order keeps the flag, so the risk
    engine still refuses one that would sell more than is held.
    """

    async def _submit_order(self, command: Any) -> None:
        order = command.order
        if order.is_reduce_only and spot(order):
            command = SimpleNamespace(order=_Unreduced(order), params=command.params)
        await super()._submit_order(command)


class SpotClosingBybitLiveExecClientFactory(BybitLiveExecClientFactory):
    """`BybitLiveExecClientFactory.create`, building the client above."""

    @staticmethod
    def create(  # type: ignore[override]
        loop: asyncio.AbstractEventLoop,
        name: str,
        config: BybitExecClientConfig,
        msgbus: MessageBus,
        cache: Cache,
        clock: LiveClock,
    ) -> SpotClosingBybitExecutionClient:
        product_types = config.product_types or BYBIT_ALL_PRODUCTS
        client = get_cached_bybit_http_client(
            environment=_resolve_environment(config.environment),
            api_key=config.api_key,
            api_secret=config.api_secret,
            base_url=config.base_url_http,
            timeout_secs=None,
            max_retries=config.max_retries,
            retry_delay_ms=config.retry_delay_initial_ms,
            retry_delay_max_ms=config.retry_delay_max_ms,
            recv_window_ms=config.recv_window_ms,
            proxy_url=config.proxy_url,
        )
        provider = get_cached_bybit_instrument_provider(
            client=client,
            product_types=tuple(product_types),
            config=config.instrument_provider,
        )
        return SpotClosingBybitExecutionClient(
            loop=loop,
            client=client,
            msgbus=msgbus,
            cache=cache,
            clock=clock,
            instrument_provider=provider,
            config=config,
            name=name,
        )
