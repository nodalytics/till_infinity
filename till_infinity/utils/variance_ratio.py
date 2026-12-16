"""Lo and MacKinlay's variance ratio and the regime it reads.

`VR(q) = Var(r_q) / (q * Var(r_1))` is 1 on a random walk, below 1 reverting and above
1 trending. `indicators/trend.VarianceRatio` drives it from registered bars and
`risk/volstate.py` labels each instrument with it; both call the functions here.
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Sequence

HORIZON = 5
WINDOW = 200
#: Observations per unit of horizon, at least: the residual bias is about `q/n`,
#: downward, and the measured table is on `indicators/trend.VR_LEAST`.
LEAST = 20
#: `z` beyond this many standard errors leaves `walk`. Homoscedastic, so an upper bound.
Z = 2.0
REGIMES = ("reverting", "walk", "trending")


def ratio(values: Sequence[float], horizon: int) -> float | None:
    """`VR(q)` over one-period returns `values`, or None on too short a sample.

    Lo and MacKinlay's unbiased overlapping estimator: the naive one reads 0.440 at
    q = 20 on a 200-observation walk. The fix is the denominator `q(n - q + 1)(1 - q/n)`
    and deviations from `q * mean`, the null's known mean.
    """
    n = len(values)
    if horizon < 2 or n < horizon * LEAST:
        return None
    mean = sum(values) / n
    one = sum((v - mean) ** 2 for v in values) / (n - 1)
    if one <= 0.0:
        return None
    sums = [sum(values[i : i + horizon]) for i in range(n - horizon + 1)]
    m = horizon * (n - horizon + 1) * (1.0 - horizon / n)
    if m <= 0.0:
        return None
    many = sum((total - horizon * mean) ** 2 for total in sums) / m
    if many <= 0.0:
        return None
    return many / one


def zscore(vr: float, n: int, horizon: int) -> float | None:
    """`VR - 1` in standard errors under the homoscedastic null, or None for no sample."""
    if n <= 0:
        return None
    variance = 2.0 * (2.0 * horizon - 1.0) * (horizon - 1.0) / (3.0 * horizon * n)
    if variance <= 0.0:
        return None
    return (vr - 1.0) / math.sqrt(variance)


def regime(z: float) -> str:
    if z > Z:
        return "trending"
    return "reverting" if z < -Z else "walk"


class Regime:
    """The regime of the trailing `window` log returns of closes, folded one at a time."""

    def __init__(self, *, horizon: int = HORIZON, window: int = WINDOW) -> None:
        if horizon < 2 or window < horizon * LEAST:
            raise ValueError(f"horizon={horizon}, window={window}: need q >= 2 and n >= {LEAST}q")
        self.horizon = horizon
        self._returns: deque[float] = deque(maxlen=window)
        self._prev = 0.0
        self.z: float | None = None
        self.label: str | None = None

    def update(self, close: float) -> str | None:
        """Fold one close; None until the window is full."""
        if close <= 0.0:
            return self.label
        if self._prev > 0.0:
            self._returns.append(math.log(close / self._prev))
        self._prev = close
        if len(self._returns) < (self._returns.maxlen or 0):
            return self.label
        vr = ratio(list(self._returns), self.horizon)
        self.z = None if vr is None else zscore(vr, len(self._returns), self.horizon)
        self.label = None if self.z is None else regime(self.z)
        return self.label


__all__ = ["HORIZON", "LEAST", "REGIMES", "WINDOW", "Regime", "Z", "ratio", "regime", "zscore"]
