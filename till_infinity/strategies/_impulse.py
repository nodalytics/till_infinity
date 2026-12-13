"""Is a band touch exhaustion, or the first leg of a break? Two causal answers.

A calibrated band cannot tell: coverage is about the marginal distribution, so
a sustained impulse makes touches by construction, and `adaptive_k` widens the
gap rather than closing it. See `research/docs/indicator-rules.md`.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field


@dataclass
class Impulse:
    """Same-direction movement over a short span, in units of the band's sigma.

    Fed closes, so it costs no second indicator and no second window. Positive
    is upward. `nan` until `span` closes have arrived.
    """

    span: int = 5
    _closes: deque[float] = field(init=False)

    def __post_init__(self) -> None:
        if self.span < 1:
            raise ValueError(f"span {self.span} is not a positive number of bars")
        self._closes = deque(maxlen=self.span + 1)

    @property
    def ready(self) -> bool:
        return len(self._closes) > self.span

    def observe(self, close: float) -> None:
        """Record a close. Call once per bar, after the decision."""
        if not math.isnan(close):
            self._closes.append(close)

    def reading(self, sigma: float) -> float:
        """The move over the span, divided by sigma. `nan` if either is absent."""
        if not self.ready or sigma <= 0.0 or math.isnan(sigma):
            return float("nan")
        return (self._closes[-1] - self._closes[0]) / sigma

    def pushes(self, side: int, sigma: float, limit: float) -> bool:
        """Whether a fade to `side` is being pushed against by its own impulse.

        A long fade is pushed against by a fall, a short fade by a rise, so the
        sign tested is the opposite of the trade's. An absent reading is not a
        refusal: a warming filter must not block every trade.
        """
        if limit <= 0.0:
            return False
        reading = self.reading(sigma)
        if math.isnan(reading):
            return False
        return reading < -limit if side > 0 else reading > limit

    def reset(self) -> None:
        self._closes.clear()


@dataclass
class Reentry:
    """Arm on a touch; fire when price closes back inside the band.

    Evidence of the turn rather than a prediction of it - the touch alone is
    the ambiguous observation. The armed side expires after `patience` bars, so
    a break that never comes back does not leave a trade waiting indefinitely.
    """

    patience: int = 20
    _side: int = 0
    _waited: int = 0

    def __post_init__(self) -> None:
        if self.patience < 1:
            raise ValueError(f"patience {self.patience} is not a positive number of bars")

    @property
    def armed(self) -> int:
        return self._side

    def arm(self, side: int) -> None:
        """Note a touch. A fresh touch on the same side restarts the clock."""
        if side:
            self._side = side
            self._waited = 0

    def fires(self, *, inside: bool) -> int:
        """The side to take now, or 0. Call once per bar, on every bar.

        Disarms whether it fires or expires, so one touch yields at most one
        entry and a stale arm cannot fire bars later.
        """
        if not self._side:
            return 0
        if inside:
            side, self._side = self._side, 0
            return side
        self._waited += 1
        if self._waited >= self.patience:
            self._side = 0
        return 0

    def reset(self) -> None:
        self._side = 0
        self._waited = 0
