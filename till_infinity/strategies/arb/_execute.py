"""A sized cycle as orders, and the orders that unwind a leg that did not fill as planned.

No venue offers an atomic multi-leg order, so every leg spends inventory the account
already holds and the legs go out together. What a short or missing fill leaves on a
node that is not a home asset is traded back to a home on the same account.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from ._graph import Book, Market, Sized, asset_of, deltas


@dataclass(frozen=True, slots=True)
class Order:
    """One leg: buy or sell `qty` base on `market`, limited at `limit`, taken IOC."""

    market: Market
    buy: bool
    qty: float
    limit: float
    leg: int = 0


@dataclass(frozen=True, slots=True)
class Done:
    """What a leg actually did: base filled at an average price."""

    qty: float = 0.0
    price: float = 0.0


def account_of(name: str) -> str:
    return name.split("@", 1)[1] if "@" in name else ""


def orders(sized: Sized) -> list[Order]:
    """The market legs, in cycle order; links send nothing."""
    out = []
    for i, f in enumerate(sized.fills):
        if f.step.market is not None:
            out.append(Order(f.step.market, f.step.buy, f.qty, f.worst, i))
    return out


def market_fills(sized: Sized) -> list:
    return [f for f in sized.fills if f.step.market is not None]


def spend(sized: Sized) -> dict[str, float]:
    """What each node pays out across the legs, before anything is paid in."""
    out: dict[str, float] = {}
    for f in market_fills(sized):
        out[f.step.src] = out.get(f.step.src, 0.0) + f.amount_in
    return out


def planned(sized: Sized) -> dict[str, float]:
    """Each node's change in holdings if every leg fills as walked."""
    return deltas(market_fills(sized))


def realised(sent: Iterable[Order], done: Mapping[int, Done]) -> dict[str, float]:
    """Each node's change from what the legs filled; a leg missing from `done` filled nothing."""
    out: dict[str, float] = {}
    for o in sent:
        d = done.get(o.leg, Done())
        if d.qty <= 0:
            continue
        m = o.market
        notional = d.qty * d.price
        if o.buy:
            out[m.quote] = out.get(m.quote, 0.0) - notional
            out[m.base] = out.get(m.base, 0.0) + d.qty * (1.0 - m.fee)
        else:
            out[m.base] = out.get(m.base, 0.0) - d.qty
            out[m.quote] = out.get(m.quote, 0.0) + notional * (1.0 - m.fee)
    return out


def residual(plan: Mapping[str, float], got: Mapping[str, float]) -> dict[str, float]:
    """What the fills left on each node against the plan."""
    names = set(plan) | set(got)
    return {n: got.get(n, 0.0) - plan.get(n, 0.0) for n in names}


def way_home(name: str, markets: Sequence[Market], homes: Iterable[str]) -> Market | None:
    """The market that trades `name` against a home asset on its own account."""
    home = set(homes)
    for m in markets:
        if m.base == name and m.quote in home:
            return m
    return None


def unwindable(sized: Sized, markets: Sequence[Market], homes: Iterable[str]) -> bool:
    """Every non-home node a leg touches can be traded back to a home on its account."""
    home = set(homes)
    for f in market_fills(sized):
        for n in (f.step.src, f.step.dst):
            if n not in home and way_home(n, markets, home) is None:
                return False
    return True


def unwind(
    left: Mapping[str, float],
    markets: Sequence[Market],
    homes: Iterable[str],
    books: Mapping[str, Book],
    slip: float = 0.002,
) -> tuple[list[Order], list[str]]:
    """Orders that take each non-home node's residual back to zero, and what could not be.

    A surplus is sold and a shortfall bought back, limited `slip` past the touch so the
    IOC still fills when the touch has moved. Under the market's minimum it is dust.
    """
    home = set(homes)
    out: list[Order] = []
    stuck: list[str] = []
    for name, amount in sorted(left.items()):
        if name in home or abs(amount) < 1e-12:
            continue
        m = way_home(name, markets, home)
        book = books.get(m.id) if m else None
        if m is None or book is None or not book.bids or not book.asks:
            stuck.append(f"{name} {amount:+.8g}: no book home")
            continue
        if amount > 0:
            qty = math.floor(amount / m.step + 1e-9) * m.step if m.step > 0 else amount
            price = book.bids[0][0] * (1 - slip)
        else:
            want = -amount / (1.0 - m.fee)
            qty = math.ceil(want / m.step - 1e-9) * m.step if m.step > 0 else want
            price = book.asks[0][0] * (1 + slip)
        if qty <= 0 or qty < m.min_qty or qty * price < m.min_notional:
            stuck.append(f"{name} {amount:+.8g}: dust under the minimum")
            continue
        out.append(Order(m, amount < 0, qty, price, -1))
    return out, stuck


def home_pnl(change: Mapping[str, float], homes: Iterable[str]) -> float:
    """The cycle's result in home units; home assets are stable coins counted at par."""
    return sum(v for n, v in change.items() if n in set(homes))


def homes_on(nodes: Iterable[str], assets: Iterable[str]) -> list[str]:
    """Every node whose asset is one of `assets`."""
    want = set(assets)
    return sorted(n for n in nodes if asset_of(n) in want)


@dataclass(frozen=True, slots=True)
class Closeout:
    """A finished cycle in home units, its residuals marked to their books."""

    pnl: float
    #: Non-home residuals worth a tradable amount, left after the unwind.
    left: tuple[str, ...] = ()
    #: Non-home residuals with no book home to price them.
    unpriced: tuple[str, ...] = ()


def close_out(
    left: Mapping[str, float],
    markets: Sequence[Market],
    homes: Iterable[str],
    books: Mapping[str, Book],
) -> Closeout:
    """Home change plus every other node's change marked at the touch it would leave by.

    A residual is dust under its market's minimum quantity, notional or one step; anything
    larger is reported, and so is one with no book to price it, and either halts the family.
    """
    home = set(homes)
    pnl = sum(v for n, v in left.items() if n in home)
    stuck: list[str] = []
    unpriced: list[str] = []
    for name, amount in sorted(left.items()):
        if name in home or abs(amount) < 1e-12:
            continue
        m = way_home(name, markets, home)
        book = books.get(m.id) if m else None
        if m is None or book is None or not book.bids or not book.asks:
            unpriced.append(f"{name} {amount:+.8g}")
            continue
        price = book.bids[0][0] if amount > 0 else book.asks[0][0]
        value = amount * price * ((1.0 - m.fee) if amount > 0 else (1.0 + m.fee))
        pnl += value
        qty = abs(amount)
        if qty >= max(m.step, m.min_qty) and qty * price >= m.min_notional:
            stuck.append(f"{name} {amount:+.8g} (~{value:+.4g} home)")
    return Closeout(pnl, tuple(stuck), tuple(unpriced))


def leg_state(order: object | None) -> str:
    """`closed`, `open` (working at the venue), `inflight` (sent, not yet acknowledged) or
    `unknown` (no order in the cache). Only `closed` may be dropped from an attempt."""
    if order is None:
        return "unknown"
    if getattr(order, "is_closed", False):
        return "closed"
    if getattr(order, "is_open", False):
        return "open"
    return "inflight"


def latency_gate(rtt_ms: float | None, feed_ms: float | None) -> tuple[float | None, bool]:
    """The latency to admit on, and whether this cycle is the probe that measures it.

    Admits on the order round trip once one exists. Before it, the feed's lag stands in for
    one cycle at the minimum size; a negative lag is clock skew, not speed, and admits none.
    """
    if rtt_ms is not None:
        return rtt_ms, False
    if feed_ms is None or feed_ms < 0:
        return None, False
    return feed_ms, True
