"""Whether price is boxed between two live swings, and its recent drift, from closed bars.

One causal fold over `(high, low, close)`, read by the market makers and by the study that
scored it (quant-research `research/docs/mm-range-drift.md`). The box is `structure.Fold`'s
latest swing high and low while neither has been closed beyond; nothing here reads an open bar.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

from .structure import Fold


@dataclass(frozen=True, slots=True)
class Reading:
    """`low`/`high` are prices or None; `drift` and `drift_se` are mean log return per bar."""

    low: float | None
    high: float | None
    #: A swing has been confirmed on each side at least once.
    warm: bool
    #: Both swings live and the last close strictly between them.
    inside: bool
    #: +1 after a close above the box, -1 below; 0 once a new box is confirmed.
    broke: int
    #: Kaufman's efficiency, |net move| / sum |moves| over the window, 0..1.
    efficiency: float | None
    drift: float | None
    drift_se: float | None

    @property
    def out(self) -> bool:
        """Warm and not inside: the state the study's gate and width arms acted on."""
        return self.warm and not self.inside

    def shrunk_drift(self) -> float:
        """`drift` times `max(0, 1 - 1/t^2)`, 0 unwarmed: a t of 1 moves nothing."""
        if self.drift is None or not self.drift_se:
            return 0.0
        t = self.drift / self.drift_se
        return self.drift * max(0.0, 1.0 - 1.0 / (t * t)) if t else 0.0

    def features(self) -> dict[str, float | int]:
        """The journal's columns; an unwarmed reading is omitted, never written as zero."""
        out: dict[str, float | int] = {"range_inside": int(self.inside), "range_broke": self.broke}
        if self.low is not None and self.high is not None:
            out["range_low"], out["range_high"] = self.low, self.high
        if self.efficiency is not None:
            out["range_efficiency"] = self.efficiency
        if self.drift is not None and self.drift_se is not None:
            out["drift_bp"], out["drift_se_bp"] = self.drift * 1e4, self.drift_se * 1e4
        return out


class RangeState:
    """`reach` bars each side of a swing; `window` log returns for efficiency and drift."""

    def __init__(self, reach: int = 5, window: int = 30, bar_seconds: int = 60) -> None:
        if window < 2:
            raise ValueError(f"drift needs at least two returns, not {window}")
        self.fold = Fold(reach=reach)
        self._returns: deque[float] = deque(maxlen=window)
        self._last: float | None = None
        self._broke = 0
        self._close: float | None = None
        self._bar_ns = bar_seconds * 1_000_000_000
        self._open: tuple[int, float, float, float] | None = None

    def observe(self, ts_ns: int, mid: float) -> None:
        """A mid, folded into `bar_seconds` bars; a bar is read only once a later mid closes it."""
        slot = ts_ns // self._bar_ns
        bar = self._open
        if bar is not None and slot > bar[0]:
            self.update(bar[1], bar[2], bar[3])
            bar = None
        if bar is None:
            self._open = (slot, mid, mid, mid)
        elif slot == bar[0]:
            self._open = (slot, max(bar[1], mid), min(bar[2], mid), mid)

    def update(self, high: float, low: float, close: float) -> None:
        """One closed bar, in arrival order."""
        fold = self.fold
        had = (fold.highs, fold.lows)
        for event in fold.update(high, low, close):
            self._broke = event.side.sign
        if (fold.highs, fold.lows) != had and fold.high_live and fold.low_live:
            self._broke = 0
        if self._last is not None and self._last > 0.0 and close > 0.0:
            self._returns.append(math.log(close / self._last))
        self._last = self._close = close

    @property
    def reading(self) -> Reading:
        fold, close = self.fold, self._close
        boxed = fold.high_live and fold.low_live and fold.high > fold.low
        low, high = (fold.low, fold.high) if boxed else (None, None)
        inside = boxed and close is not None and fold.low < close < fold.high
        efficiency = drift = se = None
        returns = self._returns
        if len(returns) == returns.maxlen:
            path = sum(abs(r) for r in returns)
            efficiency = abs(sum(returns)) / path if path > 0.0 else 0.0
            n = len(returns)
            drift = sum(returns) / n
            var = sum((r - drift) ** 2 for r in returns) / (n - 1)
            se = math.sqrt(var / n)
        warm = fold.highs > 0 and fold.lows > 0
        return Reading(low, high, warm, inside, self._broke, efficiency, drift, se)
