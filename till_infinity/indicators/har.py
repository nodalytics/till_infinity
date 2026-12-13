"""A HAR refitted as the bars arrive, beside the frozen one rather than over it.

`facts/har.py` ships coefficients from a fit nobody can re-run. This fits the
same model on a trailing window and updates per bar, which is what earns a
place in this directory: the framework drives it through
`register_indicator_for_bars`.

**It exists to be compared, not yet to be traded on.** The desk has the number
that says why: `risk/forecast.py` records a HAR reading **+0.036 against the
shelf's +0.110**, with the cause identified as *the data window, not the
model*. A rolling refit is a continuously changing data window by
construction - the same intervention made permanent - so
`reproduce-the-baseline-before-an-increment` applies and the frozen model
stays where it is until both have been run over the same bars.

**The fit is strictly causal, and that is the thing to get wrong.**
`facts/har.py` objects to a refit on the grounds that "a model refitted on the
period it trades is look-ahead". That objection is answered only if the pair
used to fit is built from bars the forecast could have seen: the target is bar
`t`'s `log|r|` and its three features are means of bars strictly before `t`.
An off-by-one that lets bar `t` into its own features would fit the thing it
predicts and read as a far better model than the frozen one, which is exactly
how this mistake announces itself - see `a-centred-smoother-is-worth-a-third-
of-an-atr`, where a window including the future read t=56.6 and t=0.0 without.
`tests/test_rolling_har.py` plants that off-by-one and requires it to fail.
"""

from __future__ import annotations

import math
from collections import deque

import numpy as np
from nautilus_trader.indicators.base import Indicator
from nautilus_trader.model.data import Bar

#: The averaging horizons, in bars: one hour, one day, five days on a
#: 15-minute clock.
#:
#: **Written out rather than imported from `facts/har.py`**, which holds the
#: same tuple. `indicators` may import `utils` and nothing else of the desk's
#: - it is the leaf every layer reads, and an indicator reaching into another
#: package is how `statespace` came to vendor its own copy of FOCuS. So the
#: duplication is forced, and `tests/test_rolling_har.py` pins the two equal
#: so a horizon changed in one place fails there rather than in a tally.
LAGS = (4, 96, 480)


class RollingHar(Indicator):
    """The HAR of `facts/har.py`, refitted on a trailing window of bars.

    Parameters
    ----------
    window : int
        Fitted pairs kept. Must exceed the longest lag by enough to estimate
        four coefficients; the default is roughly four times it.
    lags : tuple[int, ...]
        The averaging horizons, defaulting to production's `(4, 96, 480)`.
    """

    def __init__(self, window: int = 2000, lags: tuple[int, ...] = LAGS) -> None:
        super().__init__(params=[window, lags])
        if window <= len(lags) + 1:
            raise ValueError(f"window={window} cannot estimate {len(lags) + 1} coefficients")
        self.window = window
        self.lags = lags
        self._longest = max(lags)
        #: `log|r|` per bar. Bounded by the longest lag plus the window, so
        #: the memory a desk carrying one of these per feed costs is fixed.
        self._logs: deque[float] = deque(maxlen=self._longest + window + 1)
        self._rows: deque[tuple[float, ...]] = deque(maxlen=window)
        self._targets: deque[float] = deque(maxlen=window)
        self._last_close: float | None = None
        #: The fit: constant, three weights, and the smearing factor.
        self.const = 0.0
        self.weights: tuple[float, ...] = ()
        self.scale = 1.0

    def handle_bar(self, bar: Bar) -> None:
        self.update_raw(float(bar.close))

    def update_raw(self, close: float) -> None:
        """One bar's close. Returns are built here, not asked for."""
        self._set_has_inputs(True)
        previous, self._last_close = self._last_close, close
        if previous is None or previous <= 0.0 or close <= 0.0:
            return
        change = abs(math.log(close / previous))
        if change <= 0.0:
            # A repeated close. `log(0)` is not a number the fit can use, and
            # this venue produces runs of them on a quiet synthetic.
            return

        # **The features come from the bars before this one.** `self._logs`
        # has not yet been appended to, so every mean below ends at the
        # previous bar - which is what makes the pair causal.
        parts = self._parts()
        if parts is not None:
            self._rows.append((1.0, *(math.log(p) for p in parts)))
            self._targets.append(math.log(change))
        self._logs.append(math.log(change))

        if len(self._rows) >= self.window:
            self._fit()
            self._set_initialized(True)

    def _parts(self) -> tuple[float, ...] | None:
        """Mean absolute return over each lag, from bars already seen."""
        if len(self._logs) < self._longest:
            return None
        values = list(self._logs)
        out = []
        for lag in self.lags:
            window = values[-lag:]
            mean = sum(math.exp(v) for v in window) / len(window)
            if mean <= 0.0:
                return None
            out.append(mean)
        return tuple(out)

    def _fit(self) -> None:
        """Least squares on `log|r|`, then the smearing factor.

        The factor is not cosmetic: the regression is on logs, so the
        exponential of the fit is a *geometric* mean and runs about 1.6 times
        too small. `facts/har.py` records that without it a trigger of 3.0 is
        an effective 1.9 - the rule becomes a different rule.
        """
        x = np.asarray(self._rows, dtype=float)
        y = np.asarray(self._targets, dtype=float)
        beta, *_ = np.linalg.lstsq(x, y, rcond=None)
        self.const = float(beta[0])
        self.weights = tuple(float(b) for b in beta[1:])
        fitted = np.exp(x @ beta)
        mean_fitted = float(fitted.mean())
        self.scale = float(np.exp(y).mean() / mean_fitted) if mean_fitted > 0 else 1.0

    def forecast(self) -> float:
        """The next bar's mean absolute return, or 0.0 when not yet fitted.

        Zero means *no forecast* rather than *no movement*, the same
        convention `facts.har.Har.forecast` uses, so a caller's "unwarmed" and
        "no variance" branches stay separate.
        """
        if not self.initialized:
            return 0.0
        parts = self._parts()
        if parts is None:
            return 0.0
        total = self.const + sum(w * math.log(p) for w, p in zip(self.weights, parts, strict=True))
        return self.scale * math.exp(total)

    def _reset(self) -> None:
        self._logs.clear()
        self._rows.clear()
        self._targets.clear()
        self._last_close = None
        self.const = 0.0
        self.weights = ()
        self.scale = 1.0
