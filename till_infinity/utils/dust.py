"""Dust: a spot holding below what the venue will take as an order, so no sell can close it.

It is no bet - it cannot be stopped, closed or added to as one - so the book does not count
it, a sweep does not chase it, and reconciliation reports it flat.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from nautilus_trader.model.instruments import CurrencyPair


def dust(instrument: Any, qty: Any, price: Any = None) -> bool:
    """`qty` of a currency pair is under its minimum quantity, or at `price` its notional."""
    if not isinstance(instrument, CurrencyPair):
        return False
    held = Decimal(str(qty))
    floor = instrument.min_quantity
    if floor is not None and held < floor.as_decimal():
        return True
    least = instrument.min_notional
    if least is None or price is None:
        return False
    return held * Decimal(str(price)) < least.as_decimal()


def is_dust(cache: Any, position: Any) -> bool:
    """`position` is dust, priced at its open."""
    instrument = cache.instrument(position.instrument_id)
    if instrument is None:
        return False
    return dust(instrument, position.quantity, position.avg_px_open)


def live(cache: Any, positions: list) -> list:
    """`positions` less the dust."""
    return [p for p in positions if not is_dust(cache, p)]
