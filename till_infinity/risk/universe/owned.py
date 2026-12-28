"""The coins another book owns on a venue, which the market makers' universe leaves out.

One bet a coin: `carry` holds the spot and shorts the perp against one wallet balance, so a
maker quoting that coin can sell the coin the hedge is sized on. Read by the coin, not the
instrument, because spot and perp, and each quote of a base, are one coin to the wallet.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from nautilus_trader.model.identifiers import Venue

from ...utils.dust import is_dust
from ...utils.pairs import base


def coin(instrument: str) -> str:
    """`CATIUSDT-SPOT.BYBIT`, `CATIUSDT-LINEAR` and `CATIBTC` are all `CATI`."""
    return base(str(instrument))


def maker(strategy_id: Any, makers: Iterable[str]) -> bool:
    """`strategy_id` is a market maker's desk: its class, before the tag, is one of `makers`."""
    return str(strategy_id).split("-", 1)[0] in set(makers)


def owned(
    cache: Any, venue: str, configured: Iterable[str], makers: Iterable[str]
) -> dict[str, str]:
    """Coin -> why, for each coin a non-maker desk is configured on, holds or has an order on.

    A position counts unless it is fee dust, which no desk can sell; an `EXTERNAL` owner is
    not a maker, so a holding nobody claims keeps the makers off too."""
    makers = frozenset(makers)
    out = {coin(name): "configured" for name in configured}
    for position in cache.positions_open(venue=Venue(venue)):
        if maker(position.strategy_id, makers) or is_dust(cache, position):
            continue
        out.setdefault(coin(position.instrument_id.symbol.value), f"{position.strategy_id} holds")
    orders = cache.orders_open(venue=Venue(venue)) + cache.orders_inflight(venue=Venue(venue))
    for order in orders:
        if not maker(order.strategy_id, makers):
            out.setdefault(coin(order.instrument_id.symbol.value), f"{order.strategy_id} works")
    return out
