"""An EXTERNAL position on a spot account that the wallet shows never existed is dropped
after connect and before reconciliation, the first moment the account's balances are the
venue's: account events are not persisted, so a restored account's balances are stale."""

from __future__ import annotations

import asyncio
import hashlib
from decimal import Decimal
from typing import Any

from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.enums import (
    AccountType,
    LiquiditySide,
    OrderSide,
    OrderType,
    PositionSide,
)
from nautilus_trader.model.identifiers import ClientOrderId, TradeId, VenueOrderId
from nautilus_trader.model.instruments import CurrencyPair
from nautilus_trader.model.objects import Money, Price
from nautilus_trader.model.orders import MarketOrder

from till_infinity.utils.dust import dust

EXTERNAL = "EXTERNAL"


def _agrees(instrument: Any, net: Decimal, wallet: Decimal, price: Any) -> bool:
    gap = abs(net - wallet)
    return gap < instrument.size_increment.as_decimal() or dust(instrument, gap, price)


def found(cache: Any) -> list[tuple[Any, Decimal, Decimal]]:
    """`(position, wallet, net)` per EXTERNAL spot position whose removal makes the
    instrument's net agree with the wallet's base coin, where with it the net did not. A
    unified account holding spot beside perps reports MARGIN, so both types are read."""
    out = []
    for account in cache.accounts():
        if account.type not in (AccountType.CASH, AccountType.MARGIN):
            continue
        by_instrument: dict[Any, list] = {}
        for position in cache.positions_open(account_id=account.id):
            by_instrument.setdefault(position.instrument_id, []).append(position)
        for instrument_id, positions in by_instrument.items():
            instrument = cache.instrument(instrument_id)
            if not isinstance(instrument, CurrencyPair):
                continue
            balance = account.balance_total(instrument.base_currency)
            if balance is None:
                continue  # unread, which is not empty
            wallet = balance.as_decimal()
            net = sum((p.signed_decimal_qty() for p in positions), Decimal(0))
            agrees = _agrees(instrument, net, wallet, positions[0].avg_px_open)
            for position in positions:
                if position.strategy_id.value != EXTERNAL:
                    continue
                # A spot short cannot exist at the venue, so even a dust-sized one is a
                # phantom - and the engine fails startup reconciliation on it.
                if agrees and position.side != PositionSide.SHORT:
                    continue
                rest = net - position.signed_decimal_qty()
                if _agrees(instrument, rest, wallet, position.avg_px_open):
                    out.append((position, wallet, net))
                    break
    return out


def _close(client: Any, cache: Any, position: Any) -> None:
    """Close `position` in the cache at its own open price, so for no P&L. Nothing is sent."""
    instrument = cache.instrument(position.instrument_id)
    ts = client._clock.timestamp_ns()
    tag = "PHANTOM-" + hashlib.sha1(f"{position.id}-{ts}".encode()).hexdigest()[:16]
    side = OrderSide.BUY if position.side == PositionSide.SHORT else OrderSide.SELL
    order = MarketOrder(
        trader_id=client.trader_id,
        strategy_id=position.strategy_id,
        instrument_id=position.instrument_id,
        client_order_id=ClientOrderId(tag),
        order_side=side,
        quantity=position.quantity,
        init_id=UUID4(),
        ts_init=ts,
        reduce_only=True,
        tags=["PHANTOM"],
    )
    cache.add_order(order, position_id=position.id, client_id=client.id)
    ids = (position.strategy_id, position.instrument_id, order.client_order_id)
    client.generate_order_submitted(*ids, ts)
    client.generate_order_accepted(*ids, VenueOrderId(tag), ts)
    client.generate_order_filled(
        *ids,
        VenueOrderId(tag),
        None,
        TradeId(tag),
        side,
        OrderType.MARKET,
        position.quantity,
        Price(position.avg_px_open, instrument.price_precision),
        instrument.quote_currency,
        Money(0, instrument.quote_currency),
        LiquiditySide.NO_LIQUIDITY_SIDE,
        ts,
    )


async def drop(cache: Any, clients: Any, warn: Any, timeout: float = 5.0) -> list:
    """Close each `found` position in the cache, then purge it and its orders from the cache
    and its database. Never a strategy's position, and no order reaches the venue."""
    by_account = {c.account_id: c for c in clients}
    closing = []
    for position, wallet, net in found(cache):
        client = by_account.get(position.account_id)
        if client is None:
            continue
        rest = net - position.signed_decimal_qty()
        was = f"{position.side.name} {position.quantity}"
        _close(client, cache, position)
        closing.append((position.id, was, wallet, net, rest))
    waited = 0.0
    while any(cache.position(c[0]).is_open for c in closing) and waited < timeout:
        await asyncio.sleep(0.05)
        waited += 0.05
    dropped = []
    for position_id, was, wallet, net, rest in closing:
        position = cache.position(position_id)
        if position.is_open:
            warn(f"{position_id}: closing it in the cache did not land; left open")
            continue
        for client_order_id in position.client_order_ids:
            cache.purge_order(client_order_id, purge_from_database=True)
        cache.purge_position(position_id, purge_from_database=True)
        coin = cache.instrument(position.instrument_id).base_currency.code
        warn(
            f"{position_id} ({was}) dropped: the cached net for {position.instrument_id} was "
            f"{net} against {wallet} {coin} in the wallet, and {rest} without it; nothing sent"
        )
        dropped.append(position_id)
    return dropped


def install(node: Any, warn: Any) -> None:
    """Run `drop` once the clients connect, before reconciliation reads the cache."""
    kernel = node.kernel
    connected = kernel._await_engines_connected

    async def then_drop() -> bool:
        if not await connected():
            return False
        try:
            await drop(node.cache, list(kernel.exec_engine._clients.values()), warn)
        except Exception as e:
            warn(f"the phantom check failed, nothing dropped: {e!r}")
        return True

    kernel._await_engines_connected = then_drop
