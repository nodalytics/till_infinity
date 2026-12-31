"""Positions and orders on a venue this node no longer names are deleted from the cache's
database at build, and the cache reloaded from it. Nothing is sent: no client exists to send
it to. An open position dropped here is still held at the venue; its warning is the record."""

from __future__ import annotations

import json
from typing import Any

from nautilus_trader.cache.config import CacheConfig
from nautilus_trader.common.config import pyo3_config_json
from nautilus_trader.core import nautilus_pyo3
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.identifiers import ClientOrderId, PositionId

ORDER_POSITION = "index:order_position"


def found(cache: Any, index: dict[str, str], live: set[str]) -> tuple[list, list, list[str]]:
    """`(positions, orders, dangling)` outside `live`. A dangling id is an `ORDER_POSITION`
    entry whose order is not stored and whose position is absent or outside `live`; the
    integrity check logs one error per such entry at every start."""
    positions = [p for p in cache.positions() if p.instrument_id.venue.value not in live]
    orders = [o for o in cache.orders() if o.instrument_id.venue.value not in live]
    dangling = []
    for client_order_id, position_id in index.items():
        if cache.order(ClientOrderId(client_order_id)) is not None:
            continue
        position = cache.position(PositionId(position_id))
        if position is None or position.instrument_id.venue.value not in live:
            dangling.append(client_order_id)
    return positions, orders, dangling


def _reload(cache: Any) -> None:
    """`ExecutionEngine.load_cache`'s order and position steps, then its integrity check."""
    cache.clear_index()
    cache.cache_orders()
    cache.cache_order_lists()
    cache.cache_positions()
    cache.build_index()
    cache.check_integrity()


def drop(
    cache: Any, trader_id: str, config: CacheConfig, live: set[str], warn: Any
) -> tuple[list, list, list[str]]:
    """Delete `found` from the database and reload the cache; before start only, since the
    reload replaces every order and position object. Without a database nothing persisted."""
    if config.database is None:
        return [], [], []
    backing = nautilus_pyo3.RedisCacheDatabase(
        trader_id=nautilus_pyo3.TraderId(trader_id),
        instance_id=nautilus_pyo3.UUID4.from_str(UUID4().value),
        config_json=pyo3_config_json(config),
    )
    try:
        raw = backing.read(ORDER_POSITION)
        index = json.loads(raw[0]) if raw else {}
        positions, orders, dangling = found(cache, index, live)
        for position in positions:
            if position.is_open:
                warn(
                    f"{position.id} {position.side.name} {position.quantity} "
                    f"{position.instrument_id} is open on a venue this node does not run: "
                    "dropped from the cache, nothing sent - check it at the venue"
                )
            backing.delete_position(position.id.value)
        for order in orders:
            if order.is_open:
                warn(
                    f"{order.client_order_id} {order.side.name} {order.quantity} "
                    f"{order.instrument_id} is a working order on a venue this node does not "
                    "run: dropped from the cache, nothing sent - check it at the venue"
                )
            backing.delete_order(order.client_order_id.value)
        for client_order_id in dangling:
            backing.delete_order(client_order_id)
    finally:
        backing.close()
    if not (positions or orders or dangling):
        return positions, orders, dangling
    _reload(cache)
    venues = sorted({p.instrument_id.venue.value for p in positions + orders})
    warn(
        f"dropped {len(positions)} position(s) and {len(orders)} order(s) on "
        f"{', '.join(venues) or 'no venue'}, which this node does not run (it runs "
        f"{', '.join(sorted(live))}), and {len(dangling)} order index entries with no order"
    )
    return positions, orders, dangling
