"""A rescaled-range (R/S) Hurst exponent over a rolling window of bar log returns."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Sequence
from typing import Any

from nautilus_trader.indicators.base import Indicator

LAGS: tuple[int, ...] = (4, 8, 16, 32)


def _slope(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    n = len(xs)
    sx, sy = sum(xs), sum(ys)
    sxx = sum(x * x for x in xs)
    sxy = sum(x * y for x, y in zip(xs, ys, strict=True))
    denom = n * sxx - sx * sx
    return None if denom == 0.0 else (n * sxy - sx * sy) / denom


def rescaled_range(returns: Sequence[float], lags: Sequence[int] = LAGS) -> float | None:
    """The slope of log mean R/S on log lag, over non-overlapping chunks per lag.

    Population deviation, and the cumulative path's range includes its zero
    start. `None` when fewer than two lags produce a reading.
    """
    log_lags: list[float] = []
    log_rs: list[float] = []
    for lag in lags:
        if lag < 2 or lag > len(returns):
            continue
        ratios = []
        for start in range(0, len(returns) - lag + 1, lag):
            chunk = returns[start : start + lag]
            mean = sum(chunk) / lag
            running = low = high = squares = 0.0
            for value in chunk:
                deviation = value - mean
                running += deviation
                low, high = min(low, running), max(high, running)
                squares += deviation * deviation
            spread, deviation = high - low, math.sqrt(squares / lag)
            if spread > 0.0 and deviation > 0.0:
                ratios.append(spread / deviation)
        if ratios:
            log_lags.append(math.log(lag))
            log_rs.append(math.log(sum(ratios) / len(ratios)))
    return _slope(log_lags, log_rs) if len(log_lags) >= 2 else None


def expected_rescaled_range(n: int) -> float:
    """Anis and Lloyd's E[R/S] for `n` iid normal returns, without Peters' factor.

    Without it, it matches a 200,000-draw simulation to 0.001 at n = 4 to 32;
    with it, it is 12% low at n = 4.
    """
    total = sum(math.sqrt((n - i) / i) for i in range(1, n))
    return math.exp(math.lgamma((n - 1) / 2) - math.lgamma(n / 2)) / math.sqrt(math.pi) * total


def noise_slope(lags: Sequence[int] = LAGS) -> float:
    """The slope `rescaled_range` has on iid returns: 0.624 at (4, 8, 16, 32), not 0.5."""
    usable = [lag for lag in lags if lag >= 2]
    found = _slope(
        [math.log(lag) for lag in usable],
        [math.log(expected_rescaled_range(lag)) for lag in usable],
    )
    return 0.5 if found is None else found


class RescaledRange(Indicator):
    """Rolling Hurst exponent; `value` is raw R/S, `corrected` reads 0.5 on noise.

    Raw R/S at a 128-return window and lags 4-32 reads 0.620 on iid normals, so a
    raw 0.55 gate passes 90% of noise windows - `quant-research`
    `research/docs/hurst-vpin.md`. `corrected` subtracts `noise_slope(lags) - 0.5`.
    """

    def __init__(self, window: int = 128, lags: Sequence[int] = LAGS) -> None:
        if window < 2 or window > 16_384:
            raise ValueError(f"window must be in [2, 16384], got {window}")
        if sum(1 for lag in lags if 2 <= lag <= window) < 2:
            raise ValueError(f"need two lags in [2, {window}], got {tuple(lags)}")
        super().__init__([window, tuple(lags)])
        self.window = window
        self.lags = tuple(lags)
        self.bias = noise_slope(self.lags) - 0.5
        self._returns: deque[float] = deque(maxlen=window)
        self._last: float | None = None
        self.value = math.nan

    @property
    def corrected(self) -> float:
        return self.value - self.bias

    @property
    def count(self) -> int:
        return len(self._returns)

    def handle_bar(self, bar: Any) -> None:
        self.update_raw(float(bar.close))

    def update_raw(self, close: float) -> None:
        if self._last is not None and self._last > 0.0 and close > 0.0:
            self._returns.append(math.log(close / self._last))
            self._set_has_inputs(True)
        self._last = close
        if len(self._returns) < self.window:
            return
        found = rescaled_range(list(self._returns), self.lags)
        if found is not None:
            self.value = found
            self._set_initialized(True)

    def _reset(self) -> None:
        self._returns.clear()
        self._last = None
        self.value = math.nan
