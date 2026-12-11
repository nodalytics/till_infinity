"""The causal break-of-structure reading, and the numbers the rule's name states.

Moved here rather than copied, on 2026-12-11. Three rules read this one object:
`strategies_old/structure.py` trades it as `smc-bos-causal`,
`strategies_old/origins.py` gates `smc-zones` on its trend label, and the
Nautilus port in `strategies/structure.py` folds the same bars through it. A
retyped detector drifts from the one that was measured, and the drift shows up
as a *better number* rather than as an error - which is the one failure mode
this rule has already had twice, below.

Here and not in `indicators/`, which may import nothing but `utils`:
`Event.side` is a `facts.models.Side`.

## The one invariant: nothing here may read a bar that has not closed

Variant `a` of the rule took its swing timestamps from a published library and
those depend on bars *after* the swing, so a backtest knew at 09:00 what only
21:30 could tell it. Variant `b` moved the signal to when it was knowable and
still erased order blocks that later failed, so the losers left the sample with
hindsight. Both read far better than the causal version and neither can be
traded.

`Fold` is a plain state machine over `(high, low, close)` in arrival order with
no access to anything else, which is what makes that claim testable rather than
asserted - `tests/test_structure_bos.py` runs every prefix of a series through
it and requires the events in the first `n` bars to be identical to the ones
the full series produced. A fold that peeked would disagree with itself there.

## Why it is a plain class and not an `Indicator`

A `Strategy` cannot be instantiated without a `BacktestEngine` or a
`TradingNode` around it, so anything that only exists as a method on one is
testable only through a kernel nobody stands up in a unit test. The structure
reading is the part of this rule that can be wrong in a way that still trades,
so it is a plain object over three floats.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from ..utils.fractals import extreme
from .models import Side

#: Minutes a trade is held before it is closed on the clock. The `time` in the
#: rule's name, and 1,440 one-minute bars is about a day.
HOLD_MINUTES = 1_440

#: Bars each side of a swing. The `L50` in the rule's name: at M15 that is
#: about 12.5 hours each way, so these are major swings.
REACH = 50

#: Spreads the stop must clear, where one ATR is tighter than that. The `N20`.
SPREADS = 20.0


@dataclass(frozen=True, slots=True)
class Event:
    """One break, classified. `kind` is the vocabulary the rule is written in.

    `side` is the direction of the break and not of the trade: a CHoCH has a
    side and is not traded, which is exactly the distinction that has to
    survive into the tally.
    """

    #: `bos`, `choch`, or `unlabelled` for a break before any trend was named.
    kind: str
    side: Side
    #: The swing price the close went beyond.
    swing: float
    #: The trend label **after** this event, so a CHoCH's flip is visible.
    trend: int
    #: Bars since the series started, counting the one that closed beyond.
    at: int


@dataclass(slots=True)
class Fold:
    """The causal structure reading: swings, the trend label, and the breaks.

    Fed one closed bar at a time and never anything else. Everything it answers
    is a function of the bars it has already been given, which is the property
    `a` and `b` lost.
    """

    reach: int = REACH
    #: Bars each side of a swing **high** and of a swing **low**, zero meaning
    #: `reach`. Two windows rather than one is the whole per-side question: a
    #: buy break comes from a confirmed high and a sell break from a confirmed
    #: low, so a reach per side is a lookback per traded direction. Zero on
    #: both is arithmetically identical to the single-window version.
    reach_up: int = 0
    reach_down: int = 0
    #: True requires a candidate strictly beyond both windows; False admits a
    #: tie, which is what the rule's reference statement does (`high[j] ==
    #: max(...)`). Strict is the default because a tie lets a flat run nominate
    #: every bar in it, and with one live slot per side the last of them wins -
    #: so the two differ only on exact equality. Measured on this catalogue:
    #: 0 breaks of 94 moved.
    strict: bool = True
    #: `(high, low)` for the last `2 * max(reach_up, reach_down) + 1` bars. The
    #: candidate for a side is the bar exactly that side's reach back from the
    #: newest, so it is judged that many bars after it printed and not before.
    window: deque[tuple[float, float]] = field(default_factory=deque)
    #: The latest confirmed swing on each side, and whether it has triggered.
    #: One slot rather than a stack: the rule says *the latest unbroken swing*,
    #: so a new confirmation replaces the old one whether or not it was broken.
    high: float = 0.0
    low: float = 0.0
    high_live: bool = False
    low_live: bool = False
    #: The previous confirmed swing on each side, for the comparison the trend
    #: label is made of.
    last_high: float = 0.0
    last_low: float = 0.0
    #: Which way the last pair of swings stepped: +1 higher, -1 lower, 0 for
    #: equal or not yet known. Three values and not a bool, because "equal" is
    #: neither a higher high nor a lower one and the label has to keep its
    #: previous state on it.
    high_step: int = 0
    low_step: int = 0
    #: +1 uptrend, -1 downtrend, 0 before either has been established.
    trend: int = 0
    bars: int = 0
    highs: int = 0
    lows: int = 0

    def __post_init__(self) -> None:
        if self.reach < 1:
            raise ValueError(f"a swing needs at least one bar each side, not {self.reach}")
        for name in ("reach_up", "reach_down"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} is a bar count or zero, not {getattr(self, name)}")
        self.window = deque(self.window, maxlen=2 * max(self._reach(1), self._reach(-1)) + 1)

    def _reach(self, side: int) -> int:
        """This side's reach, falling back to the shared one on zero."""
        return (self.reach_up if side > 0 else self.reach_down) or self.reach

    def update(self, high: float, low: float, close: float) -> list[Event]:
        """One closed bar. Every break it produced, in order.

        A list because both sides can break on one close - a swing low
        confirmed above an older swing high makes that possible - and dropping
        the second would leave a swing marked unbroken for ever.

        Swings are confirmed before the break is checked, and on the high side
        the order cannot matter: a bar that confirms a swing high is, by the
        definition, not higher than it. On the low side it can, and confirming
        first is the choice made here - a swing is known at this close, so it
        is available to this close.
        """
        self.bars += 1
        self.window.append((high, low))
        self._confirm()
        return self._broke(close)

    def _confirm(self) -> None:
        """Promote each side's candidate, if it is one.

        Asked per side rather than once, because the two reaches can differ: a
        short side ready at `2 * reach_down + 1` bars must not wait for the
        long side's window to fill.
        """
        bars = list(self.window)
        up, down = self._reach(1), self._reach(-1)
        # **The test itself is `utils/fractals.extreme`**, shared with
        # `indicators/turns.TurningPoints`, which confirmed the same pivots by
        # writing the same comparison out. The window, the per-side reaches
        # and everything below stay here: what moved is one arithmetic test,
        # and this rule's trend label is deliberately *not* shared - a
        # latching state machine and a stateless reading of the latest pair
        # agree on 54% of bars (`tests/test_two_swing_detectors.py`).
        #
        # `strict` is passed through rather than defaulted. The old condition
        # read `strict_test or (not strict and loose_test)`, and since the
        # strict test implies the loose one, that is exactly `loose_test` when
        # `strict` is False and `strict_test` when it is True.
        candidate = extreme([bar[0] for bar in bars], up, up, high=True, strict=self.strict)
        if candidate is not None:
            self.highs += 1
            self.high_step = _step(candidate, self.last_high) if self.last_high else 0
            self.last_high = candidate
            self.high = candidate
            self.high_live = True
            self._relabel()
        candidate = extreme([bar[1] for bar in bars], down, down, high=False, strict=self.strict)
        if candidate is not None:
            self.lows += 1
            self.low_step = _step(candidate, self.last_low) if self.last_low else 0
            self.last_low = candidate
            self.low = candidate
            self.low_live = True
            self._relabel()

    def _relabel(self) -> None:
        """The trend, from the last pair of swings on each side.

        Keeps its previous value on anything that is not both-higher or
        both-lower, which is what "anything else keeps the previous state"
        means and is the reason this is not an `if/else`.
        """
        if self.high_step > 0 and self.low_step > 0:
            self.trend = 1
        elif self.high_step < 0 and self.low_step < 0:
            self.trend = -1

    def _broke(self, close: float) -> list[Event]:
        """Which live swings this close went beyond, and what each one is."""
        found: list[Event] = []
        if self.high_live and close > self.high:
            self.high_live = False
            found.append(self._classify(Side.BUY, self.high))
        if self.low_live and close < self.low:
            self.low_live = False
            found.append(self._classify(Side.SELL, self.low))
        return found

    def _classify(self, side: Side, swing: float) -> Event:
        """A break as a BOS, a CHoCH, or neither for want of a trend.

        The CHoCH flip is applied here rather than returned as a request,
        because the next bar has to see the new label whether or not anything
        acted on the event.
        """
        if self.trend == 0:
            return Event(kind="unlabelled", side=side, swing=swing, trend=0, at=self.bars)
        if self.trend != side.sign:
            self.trend = side.sign
            return Event(kind="choch", side=side, swing=swing, trend=self.trend, at=self.bars)
        return Event(kind="bos", side=side, swing=swing, trend=self.trend, at=self.bars)


def _step(price: float, previous: float) -> int:
    """+1 higher, -1 lower, 0 equal.

    The comparisons are cast rather than subtracted directly, because a
    `numpy` float makes `bool - bool` raise - and a harness folding stored bars
    hands over exactly that.
    """
    return int(price > previous) - int(price < previous)
