"""Reading a bounded oscillator, and choosing the levels to read it against.

Shared by `rsi` and `bb_reversion`, which both gate on an RSI reading.

**Two things here, and both exist because a constant was wrong.** `percent`
rescales a reading the library reports as a fraction. `AdaptiveLevels` replaces
a fixed pair of thresholds with calibrated ones, because 30/70 describes a
distribution the instrument may not have.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from till_infinity.indicators.conformal import OnlineConformal


def percent(reading: float) -> float:
    """`RelativeStrengthIndex.value` on the 0-100 scale its thresholds assume.

    **The indicator emits 0..1.** Compared against a conventional 30/70 the
    scales never meet, and the failure is silent and asymmetric: `reading < 30`
    is always true, so the oversold gate admits every candidate, while
    `reading > 70` is never true, so the overbought side cannot fire at all.
    The rule then reads as a market that only ever bottoms.

    Measured on 3,000 bars before this existed: 179 longs and 0 shorts, against
    146 and 142 once scaled - so the gate was both disabled one way and total
    the other. `rsi` fired nothing whatever, since both of its sides are
    crossings rather than levels.
    """
    return reading * 100.0


@dataclass
class AdaptiveLevels:
    """Low and high thresholds calibrated to the reading's own distribution.

    **30/70 is Wilder's 1978 convention for daily stocks, and it describes a
    distribution an instrument need not have.** Measured over 40,000 bars at
    FX 15-minute scale: on a driftless walk the pair is about right, with
    11.8% of bars below 30 and 11.7% above 70. Add a drift of 0.00008 per bar
    and the same thresholds give **2.5% below and 32.7% above** - the tenth and
    ninetieth percentiles move to 40.7 and 81.7.

    A reversion rule configured that way shorts thirteen times more often than
    it buys, on an instrument that is rising. That is not a mean-reversion rule
    with a tuning problem; it is a one-sided trend-fighter, which is the shape
    `a-martingale-cannot-pay` already refuted at a won rate of 0.470 against a
    required 0.333.

    Two calibrators rather than one, because a single band on `|reading - 50|`
    would force the pair symmetric about a centre the distribution need not
    have - the same error as a symmetric band on a skewed deviation, where a
    pooled 89.9% hid a 93.2/86.0 split.

    `observe` must be called **after** the bar's decision, like every other
    calibrator here: scoring first puts the outcome inside the window the
    threshold is drawn from.
    """

    #: Fraction of bars to leave beyond each threshold. 0.10 reproduces what
    #: 30/70 claims on a symmetric reading.
    tail: float = 0.10
    #: The reading's upper bound, used to reflect the low tail.
    #: `OnlineConformal.observe` **silently drops a negative score**, because it
    #: calibrates a magnitude - so the low side is scored as `bound - reading`
    #: rather than as `-reading`, which fed it nothing and left it never ready.
    bound: float = 100.0
    _low: OnlineConformal = field(init=False)
    _high: OnlineConformal = field(init=False)

    def __post_init__(self) -> None:
        if not 0.0 < self.tail < 0.5:
            raise ValueError(f"tail {self.tail} is not a fraction below a half")
        if self.bound <= 0.0:
            raise ValueError(f"bound {self.bound} is not positive")
        self._low = OnlineConformal(target=self.tail)
        self._high = OnlineConformal(target=self.tail)

    @property
    def levels(self) -> tuple[float, float]:
        """`(low, high)`, each `nan` until its own calibrator is ready.

        The low side calibrates on `bound - reading`, so its band is the upper
        quantile of the reflection and reflecting back gives the lower quantile
        of the reading itself.
        """
        low, high = self._low.band, self._high.band
        return (self.bound - low if not math.isnan(low) else low), high

    @property
    def ready(self) -> bool:
        return self._low.ready and self._high.ready

    def observe(self, reading: float) -> None:
        """Score one reading against both tails. After the decision."""
        if math.isnan(reading):
            return
        self._low.observe(self.bound - reading)
        self._high.observe(reading)
