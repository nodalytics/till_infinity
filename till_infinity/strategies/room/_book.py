"""The order book near the price at a signal: recorded beside it, never a gate."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable


def book_view(
    bids: Iterable[tuple[float, float]], asks: Iterable[tuple[float, float]], price: float
) -> dict[str, float]:
    """USDT within 2% each side, the biggest ask wall, and the share of repeated sizes.

    `ladder` is the share of near levels whose size appears more than once, a
    trace of bots stacking one size. `wall_pct` is absent when no ask is near,
    and `bid_ask` when the near asks hold nothing: absent is not zero.
    """
    near_bids = [(p, q) for p, q in bids if p >= price * 0.98]
    near_asks = [(p, q) for p, q in asks if p <= price * 1.02]
    bid_usd = sum(p * q for p, q in near_bids)
    ask_usd = sum(p * q for p, q in near_asks)
    wall_price, wall_usd = 0.0, 0.0
    for p, q in near_asks:
        if p * q > wall_usd:
            wall_price, wall_usd = p, p * q
    sizes = [q for _, q in near_bids + near_asks]
    seen = Counter(sizes)
    out: dict[str, float] = {
        "bid_usd_2pct": round(bid_usd),
        "ask_usd_2pct": round(ask_usd),
        "wall_usd": round(wall_usd),
        "ladder": round(sum(1 for q in sizes if seen[q] > 1) / len(sizes), 2) if sizes else 0.0,
    }
    if wall_usd:
        out["wall_pct"] = round((wall_price / price - 1) * 100, 2)
    if ask_usd > 0:
        out["bid_ask"] = round(bid_usd / ask_usd, 3)
    return out
