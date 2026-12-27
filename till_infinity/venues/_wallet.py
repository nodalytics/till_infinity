"""Spot position reports read off the wallet, for venues whose adapter reports none.

Nautilus reads no report as flat and infers a sell to close a held long - attributed to
`EXTERNAL`, so the owner's long stays open beside an EXTERNAL short. A report here states
the cache's own quantity: `make_qty` floors to the lot, and a fee taken in the coin leaves
the long off it (160.6392 HOLO), so a floored report is itself a discrepancy.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import ROUND_DOWN, Decimal
from typing import Any

from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import PositionStatusReport
from nautilus_trader.model.enums import PositionSide, PriceType
from nautilus_trader.model.objects import Quantity

from till_infinity.utils.dust import dust


def _every(_: Any) -> bool:
    return True


def holding(
    cache: Any, venue: Any, wallet: dict[Any, Decimal], spot: Callable[[Any], bool] = _every
) -> dict[Any, tuple]:
    """Per held instrument: the long positions, and the most of them the wallet can back.
    Short of them by a lot or more, floored to the lot; by less, all of them, since no
    sell could take the difference anyway."""
    longs: dict[Any, list] = {}
    for position in cache.positions_open(venue=venue):
        if position.is_long and spot(position.instrument_id):
            longs.setdefault(position.instrument_id, []).append(position)
    out = {}
    for instrument_id, positions in longs.items():
        if instrument_id not in wallet:
            continue  # unread, which is not empty
        instrument = cache.instrument(instrument_id)
        ours = sum((p.quantity.as_decimal() for p in positions), Decimal(0))
        have = max(min(ours, wallet.get(instrument_id, Decimal(0))), Decimal(0))
        step = instrument.size_increment.as_decimal()
        if ours - have < step:
            have = ours
        else:
            have = (have / step).to_integral_value(rounding=ROUND_DOWN) * step
        price = cache.price(instrument_id, PriceType.LAST) or positions[0].avg_px_open
        out[instrument_id] = (positions, have, dust(instrument, have, price))
    return out


def _report(cache: Any, instrument_id: Any, account_id: Any, net: Decimal, ts: int) -> Any:
    side = PositionSide.FLAT
    if net:
        side = PositionSide.LONG if net > 0 else PositionSide.SHORT
    return PositionStatusReport(
        account_id=account_id,
        instrument_id=instrument_id,
        position_side=side,
        quantity=Quantity(abs(net), cache.instrument(instrument_id).size_precision),
        report_id=UUID4(),
        ts_last=ts,
        ts_init=ts,
    )


def held_reports(
    cache: Any,
    venue: Any,
    account_id: Any,
    wallet: dict[Any, Decimal],
    ts: int,
    only: Any = None,
    spot: Callable[[Any], bool] = _every,
) -> list[PositionStatusReport]:
    """One report per spot instrument this node holds long at `venue`: what the `wallet` can
    back of it, never more, so coins held before or for another pair are not adopted.
    Where that is dust the report agrees with the cache, since no sell can close it."""
    reports = []
    for instrument_id, (_, have, is_dust) in holding(cache, venue, wallet, spot).items():
        if only is not None and instrument_id != only:
            continue
        net = have
        if is_dust:
            cached = cache.positions_open(instrument_id=instrument_id)
            net = sum((p.signed_decimal_qty() for p in cached), Decimal(0))
        reports.append(_report(cache, instrument_id, account_id, net, ts))
    return reports


def agreeing(cache: Any, instrument_ids: Any, account_id: Any, ts: int) -> list:
    """A report per instrument at exactly what the cache holds: nothing to reconcile."""
    reports = []
    for instrument_id in instrument_ids:
        cached = cache.positions_open(instrument_id=instrument_id)
        net = sum((p.signed_decimal_qty() for p in cached), Decimal(0))
        reports.append(_report(cache, instrument_id, account_id, net, ts))
    return reports
