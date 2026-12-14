"""FOCuS, the exact CUSUM likelihood ratio over every changepoint, on log returns.

Moved from quant-research's retired `structures/learning/focus.py`, the `Focus`
that `research/docs/zma.md` gated ZMA with; `tests/test_focus.py` pins this
copy to that one's output. That gate fed simple returns where this feeds log.
"""

from __future__ import annotations

import math
from collections import deque

from nautilus_trader.indicators.base import Indicator
from nautilus_trader.model.data import Bar

#: `zma.md`'s gate, in nats. A null of 1,000 returns ends at a median of 2.1,
#: so this is active most of the time.
THRESHOLD = 1.0

#: The alarm the desk calibrated, in nats: a false alarm every 1,389 returns on
#: real series (quant-research `statespace-paired-threshold.md`).
ALARM = 12.0

#: Returns in the trailing sd that scales each one, as `zma.md` measured.
WINDOW = 50


class OneSided:
    """The statistic for a rise in the mean (`up`) or a fall, over the pruned hull."""

    __slots__ = ("at", "hull", "seen", "statistic", "total", "up")

    def __init__(self, up: bool) -> None:
        self.up = up
        self.seen = 0
        self.total = 0.0
        self.hull: list[tuple[int, float]] = []
        self.statistic = 0.0
        self.at = 0

    def update(self, value: float, scale: float) -> None:
        if scale <= 0.0:
            return
        if not self.hull:
            self.hull = [(self.seen, self.total)]
        self.total += value / scale
        self.seen += 1
        here = (self.seen, self.total)
        best, where = 0.0, 0
        for tau, s in self.hull:
            gap = self.seen - tau
            if gap <= 0:
                continue
            diff = self.total - s if self.up else s - self.total
            if diff <= 0:
                continue
            score = diff * diff / (2.0 * gap)
            if score > best:
                best, where = score, tau
        self.statistic, self.at = best, where
        # A candidate above the chord from its neighbour to `here` is never the argmax again.
        while len(self.hull) >= 2 and _inside(self.hull[-2], self.hull[-1], here, self.up):
            self.hull.pop()
        self.hull.append(here)


def _inside(
    left: tuple[int, float], middle: tuple[int, float], right: tuple[int, float], up: bool
) -> bool:
    (x1, y1), (x2, y2), (x3, y3) = left, middle, right
    cross = (x2 - x1) * (y3 - y1) - (x3 - x1) * (y2 - y1)
    return cross <= 0 if up else cross >= 0


class Focus(Indicator):
    """`statistic` in nats, the larger of a rise and a fall in the mean log return, never reset."""

    def __init__(self, window: int = WINDOW, threshold: float = THRESHOLD) -> None:
        super().__init__(params=[window, threshold])
        if window < 7:
            raise ValueError(f"window={window} needs at least 7 returns for an sd")
        self.window = window
        self.threshold = threshold
        self._returns: deque[float] = deque(maxlen=window)
        self._last: float | None = None
        self._up, self._down = OneSided(up=True), OneSided(up=False)
        self.statistic = 0.0

    @property
    def active(self) -> bool:
        return self.statistic > self.threshold

    def handle_bar(self, bar: Bar) -> None:
        self.update_raw(float(bar.close))

    def update_raw(self, close: float) -> None:
        last, self._last = self._last, close
        if last is None or last <= 0.0 or close <= 0.0:
            return
        r = math.log(close / last)
        self._returns.append(r)
        n = len(self._returns)
        if n <= 5:
            return
        mean = sum(self._returns) / n
        scale = math.sqrt(sum((x - mean) ** 2 for x in self._returns) / (n - 1))
        if scale <= 0.0:
            return
        self._up.update(r, scale)
        self._down.update(r, scale)
        self.statistic = max(self._up.statistic, self._down.statistic)
        self._set_has_inputs(True)
        self._set_initialized(True)

    def _reset(self) -> None:
        self._returns.clear()
        self._last = None
        self._up, self._down = OneSided(up=True), OneSided(up=False)
        self.statistic = 0.0
