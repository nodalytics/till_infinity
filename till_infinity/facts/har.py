"""The frozen HAR forecast of the next bar's mean absolute return.

Here rather than inside a rule because two of them need it: the retiring
`strategies_old/volimpulse.py` and its replacement in `strategies/`. The
port could not import it from the rule it replaces - `strategies` may not
import `strategies_old`, and should not - so it had rebuilt the model and
pinned the copy with two tests comparing the coefficients row by row.

**One copy is the fix those tests were standing in for.** A coefficient
edited in one of two tables is the defect they existed to catch, and it
cannot happen to a table that exists once.

**Here and not in `indicators/`, and the line is whether the framework drives
it.** Twelve of the thirteen modules there subclass `Indicator`: they are
registered with `register_indicator_for_bars` and updated on every bar. This
is consulted rather than driven - a frozen table and a pure `forecast`, with
no state and no `update`. Its nearest neighbour is `tails.py`, the Student-t
quantile, which is the same shape.

That flips if the model ever stops being frozen. A HAR refitted on a rolling
window is something the bars update, and it would belong in `indicators/`
beside the rest of what they update.

**And that is the intended direction** - the operator's call, 2026-12-11: a
refitted HAR is what this should be, rather than coefficients shipped from a
fit nobody can re-run. So expect this file to move.

**It is a measurement and not a move, and the number that says so is already
on record.** `risk/forecast.py` carries the desk's warning about swapping a
model under a result: a HAR read **+0.036 against the shelf's +0.110**, and
the cause was **the data window, not the model**. A rolling refit is a
continuously changing data window by construction - the same intervention,
made permanent.

So the order is `reproduce-the-baseline-before-an-increment`: build the
rolling version in `indicators/` *beside* this one rather than in place of it,
run both over the same bars through the same detector, and report what the
difference is before anything trades on it. Two models that disagree are a
finding; one model quietly replaced is how a result stops being about what it
claimed to be about.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

#: The HAR components, as M15 bar counts: one hour, one day, one week.
#:
#: **Reused, not invented.** The specification says "a HAR volatility model"
#: and names no components. `research/harness/vol_gate.py` already fits one on
#: this desk's 15-minute bars with exactly these three - `har1h` over 4 bars,
#: `har1d` over 96 and `har1w` over 480 - so taking them keeps this rule's
#: denominator comparable with the one study that has measured a HAR here, and
#: `reproduce-the-baseline-before-an-increment` is the reason that matters: a
#: HAR on this desk once read +0.036 against a shelf's +0.110 and the cause was
#: the data window rather than the model.
HAR_LAGS = (4, 96, 480)


@dataclass(frozen=True, slots=True)
class Har:
    """A frozen HAR forecast of the next bar's **mean absolute** return.

    Mean absolute and not a standard deviation, because the two differ by 1.25
    for a normal and `research/harness/vol.py` records that this desk has
    already made that substitution once. The regression is on `log|r|`, so the
    exponential of its fit is a forecast of the *geometric* mean; `scale` is
    `mean(|r|) / mean(exp(fit))` over the fitting sample, frozen with the
    coefficients, and without it the forecast runs low and the trigger fires
    too often.

    `weights` is one coefficient per entry in `lags`, in the same order.
    """

    const: float
    weights: tuple[float, ...]
    scale: float
    lags: tuple[int, ...] = HAR_LAGS
    #: The last timestamp in the fitting sample, as an ISO date. Carried so a
    #: reader can see that the model was frozen before the period it is scored
    #: on rather than take it on trust.
    until: str = ""

    def __post_init__(self) -> None:
        if len(self.weights) != len(self.lags):
            raise ValueError(
                f"a HAR with {len(self.lags)} lags needs {len(self.lags)} weights, "
                f"not {len(self.weights)}"
            )
        if self.scale <= 0.0:
            raise ValueError(f"the HAR scale is a multiplier, not {self.scale}")

    def forecast(self, parts: tuple[float, ...]) -> float:
        """The forecast from the lagged mean absolute returns, or 0.0.

        Zero means *no forecast*, which happens when a component is zero - a
        run of identical closes, which this venue does produce on a quiet
        synthetic - and `log(0)` is not a number a threshold can use. Returning
        zero rather than raising keeps the caller's "unwarmed" and "no
        variance" branches separate, which `finding-edges` records as a silent
        `None` meaning four things.
        """
        if len(parts) != len(self.lags) or any(part <= 0.0 for part in parts):
            return 0.0
        total = self.const + sum(w * math.log(p) for w, p in zip(self.weights, parts, strict=True))
        return self.scale * math.exp(total)


#: The frozen HAR per feed, fitted on 15-minute bars **before 2026-02** by
#: `research/harness/vol_impulse.py` and pasted here.
#:
#: Written down rather than fitted at start-up for the reason the date is in
#: the rule at all: a model refitted on the period it trades is look-ahead, and
#: a model refitted at every deploy is a different rule on every deploy.
#: `tests/test_vol_impulse.py` pins the forecast against a stored fixture, so a
#: coefficient edited by hand fails there rather than in a tally.
#:
#: Fitted on 256,279 to 271,717 bars per feed (2015-01-02 to 2026-02-01), R2 on
#: `log|r|` of 0.109 to 0.143.
#:
#: **The lower figure said 270,969 until 2026-12-11, and was wrong.** A
#: reproduction in the research repository refit this table with production's
#: own `fit_har` and landed within 4.9e-07 of all 25 coefficients - so the fit
#: is right - but XAUUSD reproduces at 256,279 rows, not 270,969. Its R2 of
#: 0.1087 is the 0.109 this sentence already quotes, which is what says the
#: data was right and only the row count was mis-stated. The range now spans
#: the feeds instead of describing four of five. The smearing factor runs 1.59 to 1.69; without it
#: the forecast is the geometric mean of `|r|`, which is 1.6 times too small,
#: so a trigger of 3.0 would be an effective 1.9 and the rule would be a
#: different one. A feed whose entry is absent cannot trade - `FEEDS` below - and
#: absent is not zero.
HAR: dict[str, Har] = {
    "eurusd": Har(
        const=-0.993985, weights=(0.480183, 0.164227, 0.281414), scale=1.591974, until="2026-02-01"
    ),
    "usdjpy": Har(
        const=-1.051027, weights=(0.387861, 0.365304, 0.165887), scale=1.594576, until="2026-02-01"
    ),
    "gbpusd": Har(
        const=-1.055897, weights=(0.502547, 0.143602, 0.272333), scale=1.692497, until="2026-02-01"
    ),
    "usdcad": Har(
        const=-1.099654, weights=(0.445277, 0.168905, 0.300033), scale=1.619267, until="2026-02-01"
    ),
    "xauusd": Har(
        const=-0.908968, weights=(0.400155, 0.322289, 0.214609), scale=1.640173, until="2026-02-01"
    ),
}


#: Feed names that mean a key of `HAR` under another spelling. A venue names
#: the same risk differently - the live MT5 terminal calls spot gold `XAUUSD`
#: and the Deriv catalogue calls it `GOLD` - and the table above is keyed on
#: the first. `risk/exposure.py` carries the same problem and solves it by
#: holding both spellings as keys; a five-row table of fitted coefficients
#: should not be duplicated to do that, so the aliasing is here instead.
ALIASES: dict[str, str] = {"gold": "xauusd", "silver": "xagusd"}


def for_symbol(symbol: str) -> Har | None:
    """The frozen HAR for a feed, or `None` when there is not one.

    **Why a function and not `HAR.get(symbol.lower()[:6])`.** That is what
    `strategies/impulse.py` did, and it matched nothing the desk actually
    trades: an instrument id of `EUR/USD.DERIV` gives a symbol of `EUR/USD`,
    whose first six lowercased characters are `eur/us`, and `GOLD` gives
    `gold`. So the rule logged `no frozen HAR` and stopped itself on **every
    feed of the catalogue**, including the two whose coefficients are sitting
    in the table above.

    Two separate faults produced that: punctuation inside a symbol, and a
    venue's own name for an instrument. Both are normalised here, so a rule
    asks once and the answer does not depend on which venue wrote the id.

    A feed with no entry still returns `None` - absent is not zero, as `HAR`
    says - and a caller that cannot trade without one should still refuse.
    """
    bare = "".join(c for c in symbol.lower() if c.isalnum())
    if bare in ALIASES:
        bare = ALIASES[bare]
    return HAR.get(bare) or HAR.get(bare[:6])
