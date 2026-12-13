"""Volatility and volume floors, either of which admits a bar.

The volatility leg reads the bar's **true range**, not a smoothed average. A
ratio-to-own-median gate is only comparable between legs if the readings have
comparable spread, and a 14-period ATR's ratio has sd 0.146 against raw true
range's 0.593 - a ratio of 1.4 sits past ATR's 99th percentile, so it refused
everything while the same number on volume passed 29%.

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
    _prev_close: float = field(init=False, default=float("nan"), repr=False)
    _tr: float = field(init=False, default=float("nan"), repr=False)
    _last_volume: float = field(init=False, default=float("nan"), repr=False)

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

    def observe(self, *, high: float, low: float, close: float, volume: float) -> None:
        """Record a bar and keep its readings. One call per bar, before the decision.

        True range needs the previous close, so this owns that state rather than
        asking every rule to carry it.
        """
        prev = self._prev_close
        span = high - low
        tr = span if math.isnan(prev) else max(span, abs(high - prev), abs(low - prev))
        self._prev_close = close
        self._tr = tr
        self._last_volume = volume
        if not math.isnan(tr) and tr > 0.0:
            self._range.append(float(tr))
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

    def admits(self) -> bool:
        """Whether either live floor is cleared by the bar last observed.

        No arguments: the readings came from `observe`, so a rule cannot pass one
        leg a different bar from the other. A warming filter refuses nothing.
        """
        answers = [
            a
            for a in (
                self._clears(self._tr, self._range, self.vol_ratio),
                self._clears(self._last_volume, self._volume, self.volume_ratio),
            )
            if a is not None
        ]
        return True if not answers else any(answers)

    def reset(self) -> None:
        self._range.clear()
        self._volume.clear()
        self._prev_close = float("nan")
        self._tr = float("nan")
        self._last_volume = float("nan")
