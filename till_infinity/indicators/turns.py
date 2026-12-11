"""Turning points: confirmed local extrema, and their ordering.

Named for the statistic rather than for what a chart reader calls it. A
turning point is a local maximum or minimum of a series, and the question
asked of consecutive ones - is this peak above the last - is whether the
sequence of extrema is monotone. "Swing high", "market structure" and "BOS"
name the same objects in a trader's vocabulary, and the methods below keep
those words where a rule reads them.

## Where the idea came from

**Borrowed from market structure, which is the trader's framing of it**, and
kept rather than reinvented because the framing is good: it asks a question
about *two* extrema rather than one, which is what makes it a statement about
a sequence instead of a level. Read from a trend-following bot reviewed on
2026-12-11 - its construction is a fractal pivot with three bars each side,
published three bars late, with the previous confirmed pivot kept beside the
last so the pair can be compared. That is the shape implemented here.

What is not borrowed is the vocabulary. "Swing high", "break of structure"
and "change of character" are recorded where a reader will meet them and are
not identifiers: a name that says what the thing is outlives a fashion, and
what this is, is a run of local extrema continuing or ending.

**Not the turn label `research/docs/turns-fast.md` closed.** That was a fixed
drop on an hourly clock, carried by volatility alone. This is a fractal
extremum confirmed by its neighbours - a different detector, inheriting
nothing from that null. The operator's standing instruction is that a null on
a leg statistic is attribution and not a reason to stop measuring legs.

A fractal pivot: a bar whose high is the highest of the `left` bars before it
and the `right` bars after it. The consequence that makes this usable is that
**a pivot at bar `j` is not known until bar `j + right`** - the bars that
confirm it have to exist - so everything published here lags by `right` bars
and never revises.

That lag is the whole value. A swing tracker that marks an extreme as it
happens will un-mark it when a higher bar arrives, and a rule reading it gets
a different answer for the same bar depending on when it asked. These four -
`last_high`, `prev_high`, `last_low`, `prev_low` - only ever change forward.

**What a rule does with them**: `last_high > prev_high` and
`last_low > prev_low` together say the structure is making higher highs and
higher lows. A break is that, plus price crossing `last_high` on this bar
having closed at or below it on the previous one. The mirror is the short
side, and `mirror-the-series-rather-than-writing-the-short-rule-twice` is why
a caller should compute it by negating the series rather than writing it out.

Neither `indicators/pivots.py` nor Nautilus' `Swings` does this.
`pivots.py` is floor-trader pivots - R1, S1, the prior period's high and low -
which are levels computed from a finished session, not swings. `Swings`
tracks the *current* swing and exposes its direction and extent; it does not
keep the previous confirmed swing, so it cannot answer "is this high higher
than the one before it".
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

from nautilus_trader.indicators.base import Indicator
from nautilus_trader.model.data import Bar

from ..utils.state import Restorable


@dataclass(slots=True)
class Swings(Restorable):
    """The four confirmed pivots, as state that survives a restart.

    Split from the indicator the way `pivots.py` splits `Session` from
    `Sessions`: the driver folds bars, the dataclass is what persists.

    **The rolling window is deliberately not in here.** It is bounded by
    `left + right + 1`, which is a constructor argument, and
    `utils/state.restore_deque` reads a bound from a field's
    `default_factory` - which cannot know a parameter. A persisted deque with
    a parameterised bound is exactly the shape of `restore-drops-deque-maxlen`,
    where a restored deque came back unbounded and grew. These four floats are
    what a restart must not lose; the window rebuilds itself in
    `left + right + 1` bars and is cheap to lose.
    """

    last_high: float = math.nan
    prev_high: float = math.nan
    last_low: float = math.nan
    prev_low: float = math.nan


class TurningPoints(Indicator):
    """Confirmed swing pivots, and the previous one kept beside the last.

    Parameters
    ----------
    left : int
        Bars before a candidate that must not exceed it.
    right : int
        Bars after it. **This is the publication lag**: a pivot is silent
        until this many bars have closed after it.
    """

    def __init__(self, left: int = 3, right: int = 3) -> None:
        super().__init__(params=[left, right])
        if left < 1 or right < 1:
            raise ValueError(f"left={left} right={right}: a pivot needs a bar each side")
        self.left = left
        self.right = right
        #: Exactly the bars a candidate and its two shoulders occupy. The
        #: candidate sits at index `right` from the end once the deque is
        #: full, which is what makes the check a slice rather than a search.
        self._highs: deque[float] = deque(maxlen=left + right + 1)
        self._lows: deque[float] = deque(maxlen=left + right + 1)
        #: What a restart must not lose. The window above is not in it.
        self.swings = Swings()

    def handle_bar(self, bar: Bar) -> None:
        self.update_raw(float(bar.high), float(bar.low))

    def update_raw(self, high: float, low: float) -> None:
        self._set_has_inputs(True)
        self._highs.append(high)
        self._lows.append(low)
        if len(self._highs) < self._highs.maxlen:
            return

        # The candidate is the middle bar, not the newest one. Reading the
        # newest would be the lookahead this class exists to avoid: it has no
        # right-hand shoulder yet, so nothing has confirmed it.
        candidate = self.left
        highs, lows = list(self._highs), list(self._lows)
        if all(h <= highs[candidate] for i, h in enumerate(highs) if i != candidate):
            self.swings.prev_high, self.swings.last_high = self.swings.last_high, highs[candidate]
        if all(low >= lows[candidate] for i, low in enumerate(lows) if i != candidate):
            self.swings.prev_low, self.swings.last_low = self.swings.last_low, lows[candidate]
        if not math.isnan(self.swings.prev_high) and not math.isnan(self.swings.prev_low):
            self._set_initialized(True)

    def _known(self, last: float, prev: float) -> bool:
        return not math.isnan(last) and not math.isnan(prev)

    @property
    def higher_high(self) -> bool:
        """Is the last confirmed high above the one before it?"""
        return self._known(self.swings.last_high, self.swings.prev_high) and (
            self.swings.last_high > self.swings.prev_high
        )

    @property
    def lower_high(self) -> bool:
        """**Not `not higher_high`.** That would be true before any pivot
        exists and true again when two highs are equal, so a rule reading it
        would call an unwarmed desk a downtrend. Each of the four is its own
        comparison, and all four are false until two pivots are confirmed."""
        return self._known(self.swings.last_high, self.swings.prev_high) and (
            self.swings.last_high < self.swings.prev_high
        )

    @property
    def higher_low(self) -> bool:
        return self._known(self.swings.last_low, self.swings.prev_low) and (
            self.swings.last_low > self.swings.prev_low
        )

    @property
    def lower_low(self) -> bool:
        return self._known(self.swings.last_low, self.swings.prev_low) and (
            self.swings.last_low < self.swings.prev_low
        )

    @property
    def reading(self) -> str:
        """What the pair of pairs says, or `""` when it says nothing.

        The four combine into four structures, and the two that are not
        trends are the ones a trend rule most needs to recognise:

            up            higher high and higher low
            down          lower high and lower low
            broadening    higher high and lower low - both extremes further
                          out, which is volatility and not direction
            contracting   lower high and higher low - a coil, often read as
                          the trend that preceded it and not a reversal

        `""` covers three cases a caller must not merge: fewer than two
        confirmed pivots, an equal high or low (a double top is neither
        higher nor lower), and the two mixed readings above being asked for
        as a direction. **A rule that treats `""` as "down" trades its own
        warm-up**, which is the shape of defect this desk keeps finding.
        """
        if self.higher_high and self.higher_low:
            return "up"
        if self.lower_high and self.lower_low:
            return "down"
        if self.higher_high and self.lower_low:
            return "broadening"
        if self.lower_high and self.higher_low:
            return "contracting"
        return ""

    def _reset(self) -> None:
        self._highs.clear()
        self._lows.clear()
        self.swings = Swings()


def broke_down(last_low: float, previous_close: float, close: float) -> bool:
    """The mirror of `broke_up`: crossed below the last confirmed low.

    Written out rather than derived by negating the series, because the
    caller holds the structure and not the bars. Where a *rule* needs the
    short side it should negate its series and reuse one code path -
    `mirror-the-series-rather-than-writing-the-short-rule-twice`.
    """
    if math.isnan(last_low):
        return False
    return previous_close >= last_low > close


def broke_up(last_high: float, previous_close: float, close: float) -> bool:
    """Did this bar cross the last confirmed high, having been below it?

    A `@staticmethod` taking its inputs so a rule can test the break
    without an indicator and a stream of bars - the same reason
    `strategies/identity.py` made its residual pure.

    **Both halves matter.** `close > last_high` alone is true on every bar
    of a trend, so a rule reading it enters repeatedly on one move;
    requiring the previous close at or below makes it the crossing.
    """
    if math.isnan(last_high):
        return False
    return previous_close <= last_high < close


def classify(reading: str, up: bool, down: bool) -> str:
    """Name a break against the ordering that was in force.

        continuation-up     broke the last high while the extremes were
                            already rising
        continuation-down   broke the last low while they were falling
        reversal-up         broke the last high while they were falling
        reversal-down       broke the last low while they were rising
        ""                  nothing broke, or the ordering says nothing

    The second word is the direction of the break, never of what it reverses:
    `reversal-down` is price breaking *down* through the last low of a rising
    sequence.

    A trader calls the first pair a **break of structure** and the second a
    **change of character**; the live rule `smc-bos-causal` is named for the
    first. Those words are here because a reader will meet them, and are not
    identifiers, for the reason this module is not called `market_structure`.

    A function and not a method: it reads no state, so a rule can name a
    break from numbers it already holds, and a test can check every
    combination without an indicator or a stream of bars.
    """
    if not up and not down:
        return ""
    if up:
        return (
            "continuation-up" if reading == "up" else ("reversal-up" if reading == "down" else "")
        )
    return (
        "continuation-down" if reading == "down" else ("reversal-down" if reading == "up" else "")
    )
