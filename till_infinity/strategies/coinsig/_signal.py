"""The 72-hour range break the channel's futures posts follow, pure over closed bars.

Recall 0.34 (LONG) and 0.27 (SHORT) of the channel's posts within 2 h, against 0.03 for random
hours; quant-research `research/docs/coinsig-parity.md`. Timing parity only: the posts it
reproduces replay at -0.010R, so it is not a measured edge.
"""

from __future__ import annotations

from collections.abc import Sequence

LOOKBACK = 72


def side(
    high: Sequence[float], low: Sequence[float], close: Sequence[float], lookback: int = LOOKBACK
) -> int:
    """+1 when the last close is above every high of the `lookback` bars before it, -1 below
    every low, else 0. The last bar's own high and low are not read."""
    if len(close) <= lookback:
        return 0
    c = close[-1]
    if c > max(high[-lookback - 1 : -1]):
        return 1
    if c < min(low[-lookback - 1 : -1]):
        return -1
    return 0
