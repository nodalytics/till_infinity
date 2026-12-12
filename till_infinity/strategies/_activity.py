"""Volatility and volume floors, either of which admits a bar.

**What `volume` means is the venue's business.** A crypto exchange reports
traded size; MT5 reports a quote count, because `real_volume` is zero there and
there is no depth. Each floor is a multiple of that reading's own trailing
median, so the same threshold serves both - but only a venue with real size may
be sized against. Both floors off is the default and admits every bar.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field


def _median(values) -> float:
    ordered = sorted(values)
    n = len(ordered)
    if not n:
        return float("nan")
    mid = n // 2
    return ordered[mid] if n % 2 else 0.5 * (ordered[mid - 1] + ordered[mid])


@dataclass
class Activity:
    """Admit a bar when its volatility or its volume clears a floor.

    Each floor is a multiple of that reading's own trailing median, so one
    threshold serves instruments whose ranges and volumes differ by orders of
    magnitude. Zero turns a leg off; both off admits everything.
    """

    #: Multiple of the trailing median true range a bar must reach. 0 is off.
    vol_ratio: float = 0.0
    #: Multiple of the trailing median bar volume. 0 is off. On MT5 that
    #: volume is a quote count, on a crypto venue it is traded size; the
    #: ratio-to-own-median form is what lets one threshold serve both.
    volume_ratio: float = 0.0
    #: Bars each median is taken over. The window holds one more, because
    #: `observe` runs before the decision and a bar must not sit in the median
    #: it is judged against.
    span: int = 100
    _range: deque[float] = field(init=False, repr=False)
    _volume: deque[float] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.span < 2:
            raise ValueError(f"span={self.span!r}: a median needs two bars")
        if self.vol_ratio < 0.0 or self.volume_ratio < 0.0:
            raise ValueError("a floor cannot be negative")
        self._range = deque(maxlen=self.span + 1)
        self._volume = deque(maxlen=self.span + 1)

    @property
    def on(self) -> bool:
        return self.vol_ratio > 0.0 or self.volume_ratio > 0.0

    def observe(self, *, vol: float, volume: float) -> None:
        """Record a closed bar. Called after the decision, never before it."""
        if not math.isnan(vol) and vol > 0.0:
            self._range.append(float(vol))
        if not math.isnan(volume) and volume >= 0.0:
            self._volume.append(float(volume))

    def _clears(self, reading: float, window, ratio: float) -> bool | None:
        """True, False, or `None` when this leg cannot answer yet."""
        if ratio <= 0.0 or len(window) <= self.span or math.isnan(reading):
            return None
        # Drop the newest: it is this bar, already recorded by `observe`.
        middle = _median(list(window)[:-1])
        if math.isnan(middle) or middle <= 0.0:
            return None
        return reading >= ratio * middle

    def admits(self, *, vol: float, volume: float) -> bool:
        """Whether either live floor is cleared. A warming filter refuses nothing."""
        answers = [
            a
            for a in (
                self._clears(vol, self._range, self.vol_ratio),
                self._clears(volume, self._volume, self.volume_ratio),
            )
            if a is not None
        ]
        return True if not answers else any(answers)

    def reset(self) -> None:
        self._range.clear()
        self._volume.clear()
