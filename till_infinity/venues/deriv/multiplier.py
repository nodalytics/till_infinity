"""An order on an underlying, as a Deriv multiplier contract: the arithmetic, no I/O.

A multiplier pays `stake x m x (exit / entry - 1)` less a commission, so a stake of
`usd_size / m` carries the P&L of the rule's units. Every number here was measured
on Deriv on 2026-12-14; this venue's README records how.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

#: Deriv's floor on a stop loss or take profit, in money, at any stake.
LIMIT_FLOOR = 0.10


@dataclass(frozen=True, slots=True)
class Quote:
    """One multiplier's proposal for a stake, as Deriv priced it."""

    multiplier: int
    stake: float
    commission: float
    #: The largest stop loss allowed: the stop-out, in money.
    stop_loss_max: float
    stop_loss_min: float
    take_profit_max: float
    stake_min: float
    stake_max: float

    @classmethod
    def from_proposal(cls, multiplier: int, stake: float, proposal: dict) -> Quote:
        limits = proposal.get("validation_params") or {}

        def bound(name: str, end: str, default: float) -> float:
            value = (limits.get(name) or {}).get(end)
            return float(value) if value is not None else default

        return cls(
            multiplier=multiplier,
            stake=stake,
            commission=float(proposal.get("commission") or 0.0),
            stop_loss_max=bound("stop_loss", "max", stake),
            stop_loss_min=bound("stop_loss", "min", LIMIT_FLOOR),
            take_profit_max=bound("take_profit", "max", float("inf")),
            stake_min=bound("stake", "min", 0.0),
            stake_max=bound("stake", "max", float("inf")),
        )


@dataclass(frozen=True, slots=True)
class Plan:
    """What to buy: the contract, its stake, and its limits in money."""

    multiplier: int
    stake: float
    commission: float
    stop_loss: float | None
    take_profit: float | None
    #: Set when the rule's stop lay past every stop-out and was moved inside this one.
    stop_price: float | None = None


def usd_size(
    units: float, price: float, base: str, quote: str, usd_per_base: float | None = None
) -> float:
    """The position's size in USD, which is what a stake is denominated in.

    USD-quoted (EURUSD, R_75): `units x price`. USD-based (USDJPY): the units are
    dollars already. A cross (EURAUD) needs the base currency's USD price.
    """
    if quote == "USD":
        return units * price
    if base == "USD":
        return units
    if usd_per_base is None:
        raise ValueError(f"a {base}{quote} position needs {base}USD's price for its USD size")
    return units * usd_per_base


def move_money(size: float, entry: float, level: float) -> float:
    """What a move from `entry` to `level` is worth, in USD, on a position of `size` USD."""
    return size * abs(level - entry) / entry


def fit(
    quote: Quote,
    *,
    size: float,
    entry: float,
    stop: float | None,
    target: float | None,
    buffer: float,
    tighten: bool = False,
) -> Plan | str:
    """This multiplier's plan, or why it does not fit. Deriv's limits include the
    commission: stop loss = move to the stop + commission, take profit = move to the
    target - commission. The stop-out (`stop_loss_max`) must lie `buffer` beyond the
    stop, or Deriv would close the contract before the rule's stop could act."""
    m, c = quote.multiplier, quote.commission
    stop_price = None
    if not quote.stake_min <= quote.stake <= quote.stake_max:
        return f"x{m} needs a stake of {quote.stake_min} to {quote.stake_max}, not {quote.stake}"
    stop_loss = None
    if stop is not None:
        stop_loss = round(move_money(size, entry, stop) + c, 2)
        if stop_loss * (1 + buffer) > quote.stop_loss_max:
            if not tighten:
                return (
                    f"x{m} stops out at a {quote.stop_loss_max} loss, before a {stop_loss} stop"
                    f" with {buffer:.0%} room"
                )
            # Moved inside the stop-out by `buffer`; the size is the rule's, so the
            # money at risk falls with the distance and never rises.
            stop_loss = math.floor(quote.stop_loss_max / (1 + buffer) * 100) / 100
            if stop_loss - c < max(quote.stop_loss_min, LIMIT_FLOOR):
                return f"x{m} leaves no stop past its {c} commission"
            away = (stop_loss - c) * entry / size
            stop_price = entry - away if stop < entry else entry + away
        stop_loss = max(stop_loss, quote.stop_loss_min)
    take_profit = None
    if target is not None:
        take_profit = round(move_money(size, entry, target) - c, 2)
        if take_profit < LIMIT_FLOOR:
            return f"the target is worth {take_profit} after a {c} commission"
        take_profit = min(take_profit, quote.take_profit_max)
    return Plan(m, quote.stake, c, stop_loss, take_profit, stop_price)


def choose(quotes: list[Quote], **wanted) -> Plan | str:
    """The largest multiplier that fits: the smallest stake for the same position, so
    the least a gap past the stop can take. The reasons, if none does."""
    why = []
    for quote in sorted(quotes, key=lambda q: q.multiplier, reverse=True):
        plan = fit(quote, **wanted)
        if isinstance(plan, Plan):
            return plan
        why.append(plan)
    return "; ".join(why) or "no multiplier listed"


def multipliers_listed(offered: dict) -> list[int]:
    """The multipliers a `contracts_for` reply lists for `MULTUP`."""
    row = next((c for c in offered.get("available", []) if c.get("contract_type") == "MULTUP"), {})
    return [int(m) for m in row.get("multiplier_range", [])]


def proposal_request(symbol: str, kind: str, currency: str) -> dict:
    """A multiplier's proposal on `symbol`, still wanting its `amount` and `multiplier`."""
    return {
        "proposal": 1,
        "basis": "stake",
        "contract_type": kind,
        "currency": currency,
        "underlying_symbol": symbol,
    }


def stake_for(size: float, multiplier: int) -> float:
    return round(size / multiplier, 2)


def holdable(
    *, size: float, entry: float, stop: float, side: int, commission: float, floor: float
) -> float | None:
    """The stop loss Deriv can hold for a stop at `stop`, or None when it cannot.

    Deriv's stop loss is an amount lost, at least `floor`; a stop at break-even or
    past it in profit is not one, so the client must hold that stop itself.
    """
    if side * (entry - stop) <= 0:
        return None
    amount = round(move_money(size, entry, stop) + commission, 2)
    return amount if amount >= floor else None


def exit_price(
    *,
    side: int,
    entry: float,
    size: float,
    stake: float,
    sold_for: float,
    commission: float,
) -> float:
    """The close price that makes the position's P&L Deriv's, with the commission apart.

    Deriv paid `sold_for - stake`, net of the commission; gross of it the move is worth
    `sold_for - stake + commission`, which on `size` USD is a price move of that over
    `size`, times `entry`.
    """
    return entry + side * (sold_for - stake + commission) / size * entry
