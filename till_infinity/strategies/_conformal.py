"""The conformal band touch, shared by `conformal_reversion` and `options/conformal_binary`."""

from __future__ import annotations

import math
from collections.abc import Sequence

from till_infinity.indicators.conformal import OnlineConformal


def touch(close: float, centre: float, band: float) -> int:
    """+1 below the centre and past the band, -1 above it, 0 inside or while `band` is nan."""
    if math.isnan(band) or abs(close - centre) < band:
        return 0
    return 1 if close < centre else -1


def replay(calibrator: OnlineConformal, closes: Sequence[float], period: int) -> int:
    """Feed history's deviations from a `period` simple mean to a calibrator, oldest
    first, as `on_bar` would have; how many. Only into a calibrator no live bar reached:
    history after a live bar would be scored out of order."""
    fed = 0
    for i in range(period - 1, len(closes)):
        centre = sum(closes[i - period + 1 : i + 1]) / period
        calibrator.observe(abs(closes[i] - centre))
        fed += 1
    return fed
