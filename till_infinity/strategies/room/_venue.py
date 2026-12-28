"""Which market a room long is bought on - spot, or a USDT or USDC perp - and at what leverage.

Pure: the caller reads the quotes, this decides. Off unless `TRADING_ROOM_LONG_VENUE=auto`.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field

SPOT = "spot"


@dataclass(frozen=True, slots=True)
class Quote:
    """One perp as read at the signal close; fractions of price, money in the settle coin."""

    symbol: str
    settle: str
    taker: float
    volume_24h: float
    spread: float
    #: The current funding rate over 8 hours; positive is paid by longs.
    funding_8h: float
    #: The venue's leverage cap for this contract and notional; 0 where it was not read.
    tier_max: float
    #: Maintenance margin of the tier; nan where it was not read.
    mmr: float = math.nan


@dataclass(frozen=True, slots=True)
class VenueRules:
    """The chooser's thresholds, starting values from quant-research's room-venue-choice."""

    #: Liquidation at least `k` stop distances from entry ...
    k: float = 2.5
    #: ... and past the stop by `m` of the coin's worst hour against a long in 30 days.
    m: float = 1.0
    leverage_max: int = 5
    #: Maintenance margin where a quote's tier carries none.
    mmr: float = 0.025
    funding_max_8h: float = 0.0005
    #: Hours of funding the leverage keeps margin for: room's 14-day hold.
    funding_hours: float = 336.0
    #: Hours of funding the cost ranking charges: room's median hold.
    hold_hours: float = 195.0
    min_volume_x: float = 200.0
    spread_max: float = 0.005


@dataclass(frozen=True, slots=True)
class Choice:
    """`symbol` is `SPOT` or the perp's venue symbol; `rejected` names each perp passed over."""

    symbol: str
    leverage: int
    reason: str
    settle: str = ""
    rejected: tuple[tuple[str, str], ...] = field(default_factory=tuple)

    @property
    def perp(self) -> bool:
        return self.symbol != SPOT


def long_stop_distance(
    lo: float, hi: float, split: Sequence[tuple[float, float]], stop_below: float
) -> float:
    """Average entry to stop, with every leg of `hi`-down `split` filled: 9.6% on room's zone."""
    avg = sum(w * (hi - at * (hi - lo)) for at, w in split) / sum(w for _, w in split)
    return 1 - lo * (1 - stop_below) / avg


def worst_drop(low: Sequence[float], close: Sequence[float], hours: int) -> float:
    """The largest one-hour fall against a long over the last `hours`: low under prior close."""
    worst = 0.0
    for j in range(max(1, len(close) - hours), len(close)):
        if close[j - 1] > 0:
            worst = max(worst, 1 - low[j] / close[j - 1])
    return worst


def funding_drag(funding_8h: float, hours: float) -> float:
    """A long's funding over `hours` as a share of notional; never negative."""
    return max(0.0, funding_8h / 8 * hours)


def perp_leverage(stop: float, worst_hour: float, quote: Quote, rules: VenueRules) -> int:
    """`floor(1 / (max(k d, d + m worst) + funding drag + mmr))` within the config cap and the
    tier's, never under 1. 0 when the tier cannot be read."""
    if not quote.tier_max or quote.tier_max < 1:
        return 0
    mmr = quote.mmr if quote.mmr == quote.mmr else rules.mmr
    need = max(rules.k * stop, stop + rules.m * worst_hour)
    need += funding_drag(quote.funding_8h, rules.funding_hours) + mmr
    most = min(rules.leverage_max, int(quote.tier_max))
    return max(1, min(most, math.floor(1.0 / need)))


def cost(quote: Quote, rules: VenueRules) -> float:
    """Two taker fills, the spread and funding over the expected hold, as a share of notional."""
    return 2 * quote.taker + quote.spread + funding_drag(quote.funding_8h, rules.hold_hours)


def why_not(quote: Quote, notional: float, rules: VenueRules) -> str:
    """The first check a perp fails, or empty. Order is fixed so a count reads the same."""
    if quote.funding_8h > rules.funding_max_8h:
        return "funding"
    if quote.volume_24h < rules.min_volume_x * notional:
        return "volume"
    if quote.spread != quote.spread or quote.spread > rules.spread_max:
        return "spread"
    if not quote.tier_max or quote.tier_max < 1:
        return "tier"
    return ""


def choose(
    stop: float, worst_hour: float, notional: float, quotes: Sequence[Quote], rules: VenueRules
) -> Choice:
    """The cheapest perp that passes every check, at its leverage; spot when none does, with
    the reason the last perp failed (`no_perp` when there was none). `stop` and `worst_hour`
    are fractions of entry; `notional` is in the settle coin."""
    if not quotes:
        return Choice(SPOT, 1, "no_perp")
    rejected = tuple((q.symbol, w) for q in quotes if (w := why_not(q, notional, rules)))
    ok = sorted(
        (q for q in quotes if not why_not(q, notional, rules)), key=lambda q: cost(q, rules)
    )
    if not ok:
        return Choice(SPOT, 1, rejected[-1][1], rejected=rejected)
    best = ok[0]
    lev = perp_leverage(stop, worst_hour, best, rules)
    return Choice(best.symbol, lev, "cheapest", settle=best.settle, rejected=rejected)
