"""An EXTERNAL position on a spot account that the wallet shows never existed, or one beside
a rule's perp on Binance USD-M, is dropped after connect and before reconciliation, the first
moment the account's balances are the venue's: account events are not persisted, so a
restored account's balances are stale."""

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


def found(cache: Any, running: set | None = None) -> list[tuple[Any, Decimal, Decimal]]:
    """`(position, wallet, net)` per EXTERNAL spot position whose removal makes the
    instrument's net agree with the wallet's base coin, where with it the net did not; and
    per spot short whose owner is not in `running`, which no venue or rule can hold. A
    unified account holding spot beside perps reports MARGIN, so both types are read."""
    out = []
    for account in cache.accounts():
        if account.type not in (AccountType.CASH, AccountType.MARGIN):
            continue
        by_instrument: dict[Any, list] = {}
        for position in cache.positions_open(account_id=account.id):
            by_instrument.setdefault(position.instrument_id, []).append(position)
        for instrument_id, listed in by_instrument.items():
            positions = listed
            instrument = cache.instrument(instrument_id)
            if not isinstance(instrument, CurrencyPair):
                continue
            balance = account.balance_total(instrument.base_currency)
            if running is not None:
                held = balance.as_decimal() if balance is not None else Decimal(0)
                net = sum((p.signed_decimal_qty() for p in positions), Decimal(0))
                orphans = [p for p in positions if _orphan_short(p, running)]
                out += [(p, held, net) for p in orphans]
                positions = [p for p in positions if p not in orphans]
                if not positions:
                    continue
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


def _orphan_short(position: Any, running: set) -> bool:
    """A spot short left by a rule no longer run: `InventorySkew`'s -6.9 CHIP on Bybit."""
    owner = position.strategy_id.value
    return position.side == PositionSide.SHORT and owner != EXTERNAL and owner not in running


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


def shadows(cache: Any, clients: Any) -> list[tuple[Any, list[str]]]:
    """`(position, owners)` per EXTERNAL position on a Binance USD-M venue beside a rule's
    position on the same perp. The venue holds one net position per perp, so dropping these
    loses nothing: reconciliation adopts as EXTERNAL whatever the rules do not hold."""
    out = []
    for client in clients:
        kind = getattr(client, "_binance_account_type", None)
        if kind is None or not kind.is_futures:
            continue
        by_instrument: dict[Any, list] = {}
        for position in cache.positions_open(venue=client.venue):
            by_instrument.setdefault(position.instrument_id, []).append(position)
        for positions in by_instrument.values():
            owners = sorted({p.strategy_id.value for p in positions} - {EXTERNAL})
            if owners:
                out += [(p, owners) for p in positions if p.strategy_id.value == EXTERNAL]
    return out


async def drop(
    cache: Any, clients: Any, warn: Any, timeout: float = 5.0, running: set | None = None
) -> list:
    """Close each `found` and `shadows` position in the cache, then purge it and its orders
    from the cache and its database. Never a running strategy's position, and no order
    reaches the venue. `running` names the strategies the node runs; None reads every owner
    as running."""
    clients = list(clients)
    by_account = {c.account_id: c for c in clients}
    closing = []
    for position, wallet, net in found(cache, running):
        client = by_account.get(position.account_id)
        if client is None:
            continue
        rest = net - position.signed_decimal_qty()
        coin = cache.instrument(position.instrument_id).base_currency.code
        why = (
            f"the cached net for {position.instrument_id} was {net} against {wallet} {coin} "
            f"in the wallet, and {rest} without it"
        )
        closing.append((position, client, why))
    for position, owners in shadows(cache, clients):
        client = by_account.get(position.account_id)
        if client is None:
            continue
        why = (
            f"an EXTERNAL position beside {', '.join(owners)} on {position.instrument_id}, "
            "which the venue holds as one; reconciliation adopts what they do not hold"
        )
        closing.append((position, client, why))
    settling = []
    for position, client, why in closing:
        settling.append((position.id, f"{position.side.name} {position.quantity}", why))
        _close(client, cache, position)
    waited = 0.0
    while any(cache.position(s[0]).is_open for s in settling) and waited < timeout:
        await asyncio.sleep(0.05)
        waited += 0.05
    dropped = []
    for position_id, was, why in settling:
        position = cache.position(position_id)
        if position.is_open:
            warn(f"{position_id}: closing it in the cache did not land; left open")
            continue
        for client_order_id in position.client_order_ids:
            cache.purge_order(client_order_id, purge_from_database=True)
        cache.purge_position(position_id, purge_from_database=True)
        warn(f"{position_id} ({was}) dropped: {why}; nothing sent")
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
            running = {s.value for s in node.trader.strategy_ids()}
            clients = list(kernel.exec_engine._clients.values())
            await drop(node.cache, clients, warn, running=running)
        except Exception as e:
            warn(f"the phantom check failed, nothing dropped: {e!r}")
        return True

    kernel._await_engines_connected = then_drop
