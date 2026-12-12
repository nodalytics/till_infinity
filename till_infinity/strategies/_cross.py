"""When two lines crossing counts as a signal.

Shared by `macd`, `sma_cross` and `ema_cross`, which all enter on the same
test: the sign of the difference changed since the last bar.

**A cross is a change, not a state.** `fast > slow` is true on every bar of a
trend, so a rule built on the comparison re-enters after every exit for as long
as the trend holds.

Plain functions over floats: no node, no venue, no clock.
"""

from __future__ import annotations


def sign(gap: float) -> int:
    """+1, -1, or 0 when the two lines are exactly equal."""
    return 1 if gap > 0.0 else -1 if gap < 0.0 else 0


def crossed(was: int | None, now: int) -> int:
    """The side a cross entered, or 0 for no cross.

    Zero holds rather than counting. Two lines that touch and part again are
    one signal, not two: reading the equal bar as a cross out and a cross back
    in would double every entry on a flat market, which is exactly where two
    means sit closest together.
    """
    if was is None:
        return 0  # the first initialised bar is not a cross from nowhere
    if now == 0:
        return 0  # exactly equal: hold the previous side
    if was == now:
        return 0  # the same side as last bar is a state, not a cross
    return now
