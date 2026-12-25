"""Nautilus's Bybit execution client, able to close a spot holding and to reconcile one."""

from __future__ import annotations

import asyncio
from decimal import ROUND_DOWN, Decimal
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
from nautilus_trader.core.nautilus_pyo3 import BybitAccountType, BybitProductType
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import PositionStatusReport
from nautilus_trader.model.enums import (
    LiquiditySide,
    OrderSide,
    OrderType,
    PositionSide,
    PriceType,
)
from nautilus_trader.model.events import AccountState
from nautilus_trader.model.identifiers import ClientOrderId, TradeId, VenueOrderId
from nautilus_trader.model.objects import Money
from nautilus_trader.model.orders import MarketOrder

from till_infinity.utils.dust import dust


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


SETTLE_NS = 60_000_000_000


def _holding(cache: Any, venue: Any, wallet: dict[Any, Decimal]) -> dict[Any, tuple]:
    """Per held instrument: the long positions, and the most of them the wallet can back,
    floored to the lot - Bybit's own spot report rounds 0.0585 PUMP up to 0.1."""
    longs: dict[Any, list] = {}
    for position in cache.positions_open(venue=venue):
        if position.is_long:
            longs.setdefault(position.instrument_id, []).append(position)
    out = {}
    for instrument_id, positions in longs.items():
        instrument = cache.instrument(instrument_id)
        ours = sum((p.quantity.as_decimal() for p in positions), Decimal(0))
        have = max(min(ours, wallet.get(instrument_id, Decimal(0))), Decimal(0))
        step = instrument.size_increment.as_decimal()
        have = (have / step).to_integral_value(rounding=ROUND_DOWN) * step
        price = cache.price(instrument_id, PriceType.LAST) or positions[0].avg_px_open
        out[instrument_id] = (positions, have, dust(instrument, have, price))
    return out


def held_reports(
    cache: Any, venue: Any, account_id: Any, wallet: dict[Any, Decimal], ts: int
) -> list[PositionStatusReport]:
    """One report per spot instrument this node holds long at `venue`: what the `wallet` can
    back of it, never more, so coins held before or for another pair are not adopted.

    Where that is dust the report agrees with the cache, and `stranded` writes it off: a flat
    one makes Nautilus infer a fill for an EXTERNAL position, leaving the owner's long open.
    """
    reports = []
    for instrument_id, (_, have, is_dust) in _holding(cache, venue, wallet).items():
        net = have
        if is_dust:
            cached = cache.positions_open(instrument_id=instrument_id)
            net = sum((p.signed_decimal_qty() for p in cached), Decimal(0))
        side = PositionSide.FLAT
        if net:
            side = PositionSide.LONG if net > 0 else PositionSide.SHORT
        reports.append(
            PositionStatusReport(
                account_id=account_id,
                instrument_id=instrument_id,
                position_side=side,
                quantity=cache.instrument(instrument_id).make_qty(abs(net)),
                report_id=UUID4(),
                ts_last=ts,
                ts_init=ts,
            )
        )
    return reports


def stranded(cache: Any, venue: Any, wallet: dict[Any, Decimal], now: int) -> list:
    """The longs whose wallet holding is dust, which no sell can close. One changed in the
    last `SETTLE_NS` is left, since a fill can be read before the wallet shows it."""
    out = []
    for positions, _, is_dust in _holding(cache, venue, wallet).values():
        if is_dust and all(now - p.ts_last >= SETTLE_NS for p in positions):
            out.extend(positions)
    return out


def write_off(client: Any, position: Any, ts: int) -> None:
    """Close `position` in the cache with a fill the venue never saw, at the last price."""
    instrument = client._cache.instrument(position.instrument_id)
    price = client._cache.price(position.instrument_id, PriceType.LAST)
    price = price or instrument.make_price(position.avg_px_open)
    tag = f"DUST-{position.id}-{ts}"
    order = MarketOrder(
        trader_id=client.trader_id,
        strategy_id=position.strategy_id,
        instrument_id=position.instrument_id,
        client_order_id=ClientOrderId(tag),
        order_side=OrderSide.SELL,
        quantity=position.quantity,
        init_id=UUID4(),
        ts_init=ts,
        reduce_only=True,
        tags=["DUST"],
    )
    client._cache.add_order(order, position_id=position.id, client_id=client.id)
    ids = (position.strategy_id, position.instrument_id, order.client_order_id)
    client.generate_order_submitted(*ids, ts)
    client.generate_order_accepted(*ids, VenueOrderId(tag), ts)
    client.generate_order_filled(
        *ids,
        VenueOrderId(tag),
        None,
        TradeId(tag),
        OrderSide.SELL,
        OrderType.MARKET,
        position.quantity,
        price,
        instrument.quote_currency,
        Money(0, instrument.quote_currency),
        LiquiditySide.NO_LIQUIDITY_SIDE,
        ts,
    )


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

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._written_off: set = set()

    async def generate_position_status_reports(self, command: Any) -> list[PositionStatusReport]:
        """On spot, `held_reports` over the wallet. The adapter reports nothing there, which
        reconciliation reads as flat, closing a held long by inference with the coins still in
        the wallet. A failed wallet read raises, so the check skips the venue.
        """
        if self._product_types != [BybitProductType.SPOT]:
            return await super().generate_position_status_reports(command)
        held = {p.instrument_id for p in self._cache.positions_open(venue=self.venue)}
        if not held:
            return []
        state = await self._http_client.request_account_state(
            account_type=BybitAccountType.UNIFIED, account_id=self.pyo3_account_id
        )
        coins = {
            b.total.currency.code: b.total.as_decimal()
            for b in AccountState.from_dict(state.to_dict()).balances
        }
        wallet = {
            i: coins.get(self._cache.instrument(i).base_currency.code, Decimal(0)) for i in held
        }
        ts = self._clock.timestamp_ns()
        for position in stranded(self._cache, self.venue, wallet, ts):
            if (position.id, position.ts_opened) not in self._written_off:
                self._written_off.add((position.id, position.ts_opened))
                self._log.warning(
                    f"{position.id}: {wallet.get(position.instrument_id)} in the wallet is dust, "
                    "below what the venue will sell; closed in the cache, nothing sent"
                )
                write_off(self, position, ts)
        reports = held_reports(self._cache, self.venue, self.account_id, wallet, ts)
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
