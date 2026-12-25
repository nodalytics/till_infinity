"""Nautilus's Bybit execution client, able to close a spot holding and to reconcile one."""

from __future__ import annotations

import asyncio
from decimal import Decimal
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
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import PositionStatusReport
from nautilus_trader.model.enums import PositionSide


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


def held_reports(
    cache: Any, venue: Any, account_id: Any, wallet: dict[Any, Decimal], ts: int
) -> list[PositionStatusReport]:
    """One report per spot instrument this node holds open at `venue`, never more than the
    `wallet` holds of its coin and never more than the node holds.

    Smaller where the wallet is short, so a holding sold elsewhere is taken off; never
    larger, so coins the account held before - or holds for another pair - are not adopted.
    """
    held: dict[Any, Decimal] = {}
    for position in cache.positions_open(venue=venue):
        if position.is_long:
            key = position.instrument_id
            held[key] = held.get(key, Decimal(0)) + position.quantity.as_decimal()
    reports = []
    for instrument_id, ours in held.items():
        instrument = cache.instrument(instrument_id)
        qty = instrument.make_qty(min(ours, wallet.get(instrument_id, Decimal(0))))
        reports.append(
            PositionStatusReport(
                account_id=account_id,
                instrument_id=instrument_id,
                position_side=PositionSide.LONG if qty.as_double() > 0 else PositionSide.FLAT,
                quantity=qty,
                report_id=UUID4(),
                ts_last=ts,
                ts_init=ts,
            )
        )
    return reports


class SpotClosingBybitExecutionClient(BybitExecutionClient):
    """Sends a reduce-only spot order as a plain one, and reports spot positions from the wallet.

    The adapter denies `UNSUPPORTED_REDUCE_ONLY_SPOT`, which refuses every stop and
    every `close_position` on spot. The cached order keeps the flag, so the risk
    engine still refuses one that would sell more than is held.
    """

    async def _submit_order(self, command: Any) -> None:
        order = command.order
        if order.is_reduce_only and spot(order):
            command = SimpleNamespace(order=_Unreduced(order), params=command.params)
        await super()._submit_order(command)

    async def generate_position_status_reports(self, command: Any) -> list[PositionStatusReport]:
        """On spot, `held_reports` over the wallet. The adapter reports nothing there, which
        reconciliation reads as flat, closing a held long by inference with the coins still in
        the wallet. A failed wallet read raises, so the check skips the venue.
        """
        if self._product_types != [BybitProductType.SPOT]:
            return await super().generate_position_status_reports(command)
        wallet: dict[Any, Decimal] = {}
        self._http_client.set_use_spot_position_reports(True)
        held = {p.instrument_id for p in self._cache.positions_open(venue=self.venue)}
        for instrument_id in held:
            if command.instrument_id is not None and instrument_id != command.instrument_id:
                continue
            for raw in await self._http_client.request_position_status_reports(
                account_id=self.pyo3_account_id,
                product_type=BybitProductType.SPOT,
                instrument_id=nautilus_pyo3.InstrumentId.from_str(instrument_id.value),
            ):
                report = PositionStatusReport.from_pyo3(raw)
                long = report.position_side == PositionSide.LONG
                wallet[report.instrument_id] = report.quantity.as_decimal() if long else Decimal(0)
        reports = held_reports(
            self._cache, self.venue, self.account_id, wallet, self._clock.timestamp_ns()
        )
        if command.instrument_id is not None:
            reports = [r for r in reports if r.instrument_id == command.instrument_id]
        return reports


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
