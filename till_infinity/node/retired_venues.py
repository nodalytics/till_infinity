"""Positions and orders on a venue this node no longer names, or of a strategy it does not
run, are deleted from the cache's database at build, and the cache reloaded from it. Nothing
is sent. An open position dropped here may still be held at the venue; its warning is the
record. `EXTERNAL` on a running venue is reconciliation's and is never dropped."""

from __future__ import annotations

import json
from typing import Any

from nautilus_trader.cache.config import CacheConfig
from nautilus_trader.common.config import pyo3_config_json
from nautilus_trader.core import nautilus_pyo3
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.identifiers import ClientOrderId, PositionId

ORDER_POSITION = "index:order_position"
EXTERNAL = "EXTERNAL"


def _retired(record: Any, live: set[str], running: set[str] | None) -> str:
    """Why `record` belongs to nothing this node runs: "venue", "strategy" or ""."""
    if record.instrument_id.venue.value not in live:
        return "venue"
    strategy = record.strategy_id.value
    if running is not None and strategy != EXTERNAL and strategy not in running:
        return "strategy"
    return ""


def found(
    cache: Any, index: dict[str, str], live: set[str], running: set[str] | None = None
) -> tuple[list, list, list[str]]:
    """`(positions, orders, dangling)` outside `live`, or of a strategy outside `running`
    when it is given. A dangling id is an `ORDER_POSITION` entry whose order is not stored
    and whose position is absent or dropped; the integrity check logs one per start."""
    positions = [p for p in cache.positions() if _retired(p, live, running)]
    orders = [o for o in cache.orders() if _retired(o, live, running)]
    dangling = []
    for client_order_id, position_id in index.items():
        if cache.order(ClientOrderId(client_order_id)) is not None:
            continue
        position = cache.position(PositionId(position_id))
        if position is None or _retired(position, live, running):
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


def _where(record: Any, live: set[str], running: set[str] | None) -> str:
    if _retired(record, live, running) == "venue":
        return "on a venue this node does not run"
    return f"for {record.strategy_id}, a strategy this node does not run"


def drop(
    cache: Any,
    trader_id: str,
    config: CacheConfig,
    live: set[str],
    warn: Any,
    running: set[str] | None = None,
) -> tuple[list, list, list[str]]:
    """Delete `found` from the database and reload the cache; before start only, since the
    reload replaces every order and position object. Without a database nothing persisted.
    `running` is every strategy id the node registered; None leaves strategies alone."""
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
        positions, orders, dangling = found(cache, index, live, running)
        for position in positions:
            if position.is_open:
                warn(
                    f"{position.id} {position.side.name} {position.quantity} "
                    f"{position.instrument_id} is open {_where(position, live, running)}: "
                    "dropped from the cache, nothing sent - check it at the venue"
                )
            backing.delete_position(position.id.value)
        for order in orders:
            if order.is_open:
                warn(
                    f"{order.client_order_id} {order.side.name} {order.quantity} "
                    f"{order.instrument_id} is a working order {_where(order, live, running)}: "
                    "dropped from the cache, nothing sent - check it at the venue"
                )
            backing.delete_order(order.client_order_id.value)
        for client_order_id in dangling:
            backing.delete_order(client_order_id)
    finally:
        backing.close()
    if not (positions or orders or dangling):
        return positions, orders, dangling
    _reload(cache)
    records = positions + orders
    venues = sorted({r.instrument_id.venue.value for r in records} - live)
    strategies = sorted(
        {r.strategy_id.value for r in records if _retired(r, live, running) == "strategy"}
    )
    warn(
        f"dropped {len(positions)} position(s) ({sum(p.is_open for p in positions)} open) "
        f"and {len(orders)} order(s) - venues this node does not run: "
        f"{', '.join(venues) or 'none'} (it runs {', '.join(sorted(live))}); strategies it "
        f"does not run: {', '.join(strategies) or 'none'} - and {len(dangling)} order "
        "index entries with no order"
    )
    return positions, orders, dangling
