"""Option legs and their greeks, with no venue in them.

A `Contract` is what a leg needs to know about an option and a `Greeks` is a
reading of it, so a venue that publishes greeks (Bybit) and one whose greeks are
computed from a stated volatility (Deriv) feed the same book arithmetic.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from nautilus_trader.model.enums import OptionKind

NS = 1_000_000_000

#: Bybit options, non-VIP: fee = min(rate * index, 7% * option price) * size.
#: "Options Trading: Fees Explained", bybit.com help centre, updated 2026-08-19.
BYBIT_OPTION_MAKER = 0.0002
BYBIT_OPTION_TAKER = 0.0003
BYBIT_OPTION_FEE_CAP = 0.07
#: Bybit perpetuals, non-VIP taker - what a market hedge pays. "Trading Fee Structure".
BYBIT_PERP_TAKER = 0.00055


@dataclass(frozen=True, slots=True)
class Contract:
    """An option as a leg sees it. `id` is whatever the venue routes on."""

    id: object
    kind: OptionKind
    strike: float
    expiry_ns: int
    underlying: str

    @classmethod
    def of(cls, instrument: object) -> Contract | None:
        """From a Nautilus option instrument, or None for anything that is not one."""
        kind = getattr(instrument, "option_kind", None)
        strike = getattr(instrument, "strike_price", None)
        expiry = getattr(instrument, "expiration_ns", None)
        if kind is None or strike is None or expiry is None:
            return None
        underlying = getattr(instrument, "underlying", "")
        code = getattr(underlying, "code", underlying)
        return cls(instrument.id, kind, float(strike), int(expiry), str(code))  # type: ignore[attr-defined]


@dataclass(frozen=True, slots=True)
class Greeks:
    """Per one unit of the option. Delta is in underlying units; `ts_ns` is when it was true."""

    delta: float
    gamma: float
    vega: float
    theta: float
    ts_ns: int
    iv: float | None = None
    underlying: float | None = None

    @classmethod
    def of(cls, reading: object) -> Greeks:
        """From a Nautilus `OptionGreeks`, the venue's own reading."""
        r = reading
        return cls(
            delta=float(r.delta),  # type: ignore[attr-defined]
            gamma=float(r.gamma),  # type: ignore[attr-defined]
            vega=float(r.vega),  # type: ignore[attr-defined]
            theta=float(r.theta),  # type: ignore[attr-defined]
            ts_ns=int(r.ts_event),  # type: ignore[attr-defined]
            iv=None if r.mark_iv is None else float(r.mark_iv),  # type: ignore[attr-defined]
            underlying=None if r.underlying_price is None else float(r.underlying_price),  # type: ignore[attr-defined]
        )


@dataclass(frozen=True, slots=True)
class Leg:
    """A held option: signed quantity in contracts, negative when short."""

    contract: Contract
    quantity: float


def contracts_at(cache: object, venue: object) -> list[Contract]:
    """Every option the cache holds at `venue`, as contracts."""
    found = (Contract.of(i) for i in cache.instruments(venue=venue))  # type: ignore[attr-defined]
    return [c for c in found if c is not None]


def over_cap(held: float, add: float, cap: float) -> bool:
    """Whether adding `add` contracts to a leg holding `held` takes |position| past `cap`."""
    return abs(held) + abs(add) > cap + 1e-12


def expiries(contracts: Iterable[Contract], underlying: str, after_ns: int) -> list[int]:
    """Distinct expiries on `underlying` later than `after_ns`, soonest first."""
    return sorted(
        {c.expiry_ns for c in contracts if c.underlying == underlying and c.expiry_ns > after_ns}
    )


def at_expiry(contracts: Iterable[Contract], underlying: str, expiry_ns: int) -> list[Contract]:
    """The chain at one expiry, sorted by strike."""
    chain = (c for c in contracts if c.underlying == underlying and c.expiry_ns == expiry_ns)
    return sorted(chain, key=lambda c: c.strike)


def nearest_expiry(
    contracts: Iterable[Contract], underlying: str, now_ns: int, min_ns: int = 0
) -> list[Contract]:
    """The chain at the soonest expiry at least `min_ns` away, sorted by strike."""
    pool = list(contracts)
    soonest = expiries(pool, underlying, now_ns + min_ns)
    return at_expiry(pool, underlying, soonest[0]) if soonest else []


def by_percentile(contracts: Sequence[Contract], kind: OptionKind, rank: float) -> Contract | None:
    """The strike at `rank` (0..1) of one kind, sorted by strike.

    Strike order stands in for delta order at one expiry; it is not a delta.
    """
    side = [c for c in contracts if c.kind == kind]
    if not side:
        return None
    return side[min(len(side) - 1, max(0, int(rank * len(side))))]


def by_delta(
    contracts: Sequence[Contract], readings: dict[object, Greeks], kind: OptionKind, target: float
) -> Contract | None:
    """The contract of `kind` whose venue delta is nearest `target`, among those with a reading."""
    held = [c for c in contracts if c.kind == kind and c.id in readings]
    return min(held, key=lambda c: abs(readings[c.id].delta - target), default=None)


def atm(contracts: Sequence[Contract], kind: OptionKind, spot: float) -> Contract | None:
    """The contract of `kind` with the strike nearest `spot`."""
    side = [c for c in contracts if c.kind == kind]
    return min(side, key=lambda c: abs(c.strike - spot), default=None)


def beyond(contracts: Sequence[Contract], short: Contract, steps: int) -> Contract | None:
    """The same-kind contract `steps` strikes further out of the money than `short`, or None."""
    side = [c for c in contracts if c.kind == short.kind and c.expiry_ns == short.expiry_ns]
    side.sort(key=lambda c: c.strike, reverse=short.kind == OptionKind.PUT)
    at = next((i for i, c in enumerate(side) if c.id == short.id), None)
    if at is None or at + steps >= len(side):
        return None
    return side[at + steps]


def book_delta(legs: Iterable[Leg], greeks: dict[object, Greeks], hedge: float) -> float | None:
    """Net delta in underlying units, or None when any held leg has no reading."""
    total = hedge
    for leg in legs:
        if leg.quantity == 0:
            continue
        reading = greeks.get(leg.contract.id)
        if reading is None:
            return None
        total += reading.delta * leg.quantity
    return total


def book_greek(legs: Iterable[Leg], greeks: dict[object, Greeks], name: str) -> float:
    """Sum of one greek over the held legs that have a reading."""
    return sum(
        getattr(greeks[leg.contract.id], name) * leg.quantity
        for leg in legs
        if leg.contract.id in greeks
    )


def stale(
    legs: Iterable[Leg], greeks: dict[object, Greeks], now_ns: int, limit_s: float
) -> list[object]:
    """Ids of the legs whose reading is missing or older than `limit_s`."""
    out = []
    for leg in legs:
        reading = greeks.get(leg.contract.id)
        if reading is None or now_ns - reading.ts_ns > limit_s * NS:
            out.append(leg.contract.id)
    return out


def payoff(contract: Contract, spot: float) -> float:
    """Value at expiry of one long unit, in quote currency."""
    if contract.kind == OptionKind.CALL:
        return max(0.0, spot - contract.strike)
    return max(0.0, contract.strike - spot)


def stress_loss(legs: Iterable[Leg], spot: float, move: float) -> float:
    """Worst intrinsic loss of the legs if spot gaps `move` (0.30 = 30%) either way.

    Premium received and the hedge are both left out, so this overstates the
    loss on a short book and is the number to size against, not to expect.
    """
    held = list(legs)
    worst = 0.0
    for gapped in (spot * (1.0 + move), spot * (1.0 - move)):
        value = sum(leg.quantity * payoff(leg.contract, gapped) for leg in held)
        worst = max(worst, -value)
    return worst


def tail_slope(legs: Iterable[Leg]) -> float:
    """Payoff per unit of spot as spot runs to infinity: the net call quantity.

    Negative means the book loses without limit on a rally - undefined risk.
    """
    return sum(leg.quantity for leg in legs if leg.contract.kind == OptionKind.CALL)


def max_loss(legs: Iterable[Leg], credit: float) -> float:
    """Worst loss at a shared expiry, net of `credit` received (negative for a debit).

    Checked at zero and at every strike, where the payoff's kinks are; `inf` when
    `tail_slope` is negative. Legs on different expiries are out of its scope.
    """
    held = list(legs)
    if tail_slope(held) < 0:
        return math.inf
    spots = [0.0, *(leg.contract.strike for leg in held)]
    worst = max(-sum(leg.quantity * payoff(leg.contract, s) for leg in held) for s in spots)
    return max(0.0, worst - credit)


def breakeven_move(theta_per_day: float, gamma: float) -> float:
    """The daily move, in price, at which a hedged option's gamma pays its theta.

    `1/2 gamma dS^2 = |theta|`; Bybit's theta is per calendar day and its gamma per
    unit of price (checked against Black-Scholes on the live chain, 2026-12-13).
    """
    if gamma == 0:
        return math.inf
    return math.sqrt(2.0 * abs(theta_per_day) / abs(gamma))


def index_fee(rate: float, index: float, price: float, size: float, cap: float) -> float:
    """Bybit's option fee: `min(rate * index, cap * price) * |size|`, in quote currency."""
    return min(rate * index, cap * price) * abs(size)


def hedge_size(delta: float, band: float, step: float) -> float:
    """Signed hedge in underlying units that returns `delta` to zero, or 0 inside the band.

    Rounded toward zero onto the hedge's lot `step`, so the residual is under one step.
    """
    if abs(delta) <= band or step <= 0:
        return 0.0
    steps = int(abs(delta) / step + 1e-9)
    return -steps * step if delta > 0 else steps * step
