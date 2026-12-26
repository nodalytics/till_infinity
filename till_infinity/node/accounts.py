"""A cached account whose type the venue no longer reports is dropped before connect."""

from __future__ import annotations

from typing import Any

from nautilus_trader.cache.config import CacheConfig
from nautilus_trader.common.config import pyo3_config_json
from nautilus_trader.core import nautilus_pyo3
from nautilus_trader.core.uuid import UUID4


def _issuer(client: Any) -> str | None:
    if client.account_id is not None:
        return client.account_id.get_issuer()
    return client.venue.value if client.venue is not None else None


def stale(cache: Any, clients: Any) -> list[tuple[Any, Any, Any]]:
    """`(account_id, cached type, client's type)` for each cached account a client disowns."""
    wants = {_issuer(c): c.account_type for c in clients if _issuer(c) is not None}
    return [
        (a.id, a.type, wants[a.id.get_issuer()])
        for a in cache.accounts()
        if a.id.get_issuer() in wants and a.type != wants[a.id.get_issuer()]
    ]


def drop_stale(node: Any, config: CacheConfig, warn: Any) -> list[tuple[Any, Any, Any]]:
    """Delete each stale account from the database and reload the cache's accounts.
    Only before start: the reload replaces the in-memory accounts with the database's,
    and `Account.apply` refuses a state of another type, which fails the venue's connect."""
    found = stale(node.cache, node.kernel.exec_engine._clients.values())
    if not found:
        return []
    if config.database is not None:
        backing = nautilus_pyo3.RedisCacheDatabase(
            trader_id=nautilus_pyo3.TraderId(node.trader_id.value),
            instance_id=nautilus_pyo3.UUID4.from_str(UUID4().value),
            config_json=pyo3_config_json(config),
        )
        for account_id, _, _ in found:
            backing.delete(f"accounts:{account_id.value}", None)
        backing.close()
    node.cache.cache_accounts()
    for account_id, held, wanted in found:
        warn(
            f"{account_id} was cached as {held.name} and the venue now reports {wanted.name}: "
            "the cached account is dropped and rebuilt from the venue's state at connect"
        )
    left = stale(node.cache, node.kernel.exec_engine._clients.values())
    if left:
        raise RuntimeError(f"stale cached accounts survived their deletion: {left}")
    return found
