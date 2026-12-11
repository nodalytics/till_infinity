"""What became of a break, which is a decision and not a measurement.

`indicators/turns.py` measures the series: it folds bars and reports what
the extrema are doing, and two rules reading the same instrument should
get the same answer from it. This is the other kind of state - *the break
I am currently watching* - which belongs to whoever took the decision.

**The practical test is that two strategies on one feed want one
`TurningPoints` and two of these.** They may have entered on different
breaks, and a watch living on the indicator would have each seeing the
other's. `strategies/bands.py` keeps its own standing side for the same
reason rather than asking an indicator to remember it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from ..utils.state import Restorable


@dataclass(slots=True)
class BreakWatch(Restorable):
    """What became of the last break. **A strategy owns one of these.**

    Deliberately not on `TurningPoints`. An indicator measures the series: it
    folds bars and reports what the extrema are doing, and two rules reading
    the same instrument should get the same answer from it. This is the other
    kind of state - *the break I am currently watching* - which belongs to
    whoever took the decision, the same way `strategies/bands.py` keeps its
    own standing side rather than asking an indicator for it.

    The practical test is that two strategies on one feed want one
    `TurningPoints` and two of these: they may have entered on different
    breaks, and a shared watch would have each seeing the other's.

    Three outcomes, and only the break is common to them:

    *trap* - a false break. Whoever entered on it is offside and must exit,
    which adds their pressure to the move against them, so it can be fast.
    But it runs counter to the larger trend that was in force, so momentum
    behind it is weak and it rolls over readily: good entry price, poor
    momentum, and risk the structure does not define.

    *flip* - price returned to the broken level and it held, old supply now
    acting as demand. Momentum and entry are both decent and the risk *is*
    defined: a stop the other side of the level is a statement about the
    structure rather than a chosen distance.

    *holding* - the break ran without offering either. Worst entry price of
    the three, best momentum.
    """

    #: +1 watching a break above a high, -1 below a low, 0 watching nothing.
    side: int = 0
    level: float = math.nan
    #: Price has come back to the level without closing through it.
    returned: bool = False

    def watch(self, side: int, level: float) -> None:
        """Start watching a break. A new one replaces the old: the question
        is always about the most recent break, not a backlog of them."""
        self.side = side
        self.level = level
        self.returned = False

    def follow_through(self, close: float) -> str:
        """`trap`, `flip`, `holding`, or `""` when nothing is being watched.

        **`""` is not "nothing happened".** It covers both no break under
        watch and - after a verdict - that the verdict was already given. A
        caller that merges `""` with `holding` takes the breakout entry while
        believing it took the pullback, which is the breakout's entry price
        at the pullback's risk budget.
        """
        if self.side == 0 or math.isnan(self.level):
            return ""
        if (close - self.level) * self.side < 0:
            self.side = 0
            return "trap"
        if self.returned:
            self.side = 0
            return "flip"
        if (close - self.level) * self.side <= 0.0:
            # Back at the level without closing through it. A candidate flip,
            # confirmed by the next close that stays the right side.
            self.returned = True
        return "holding"
