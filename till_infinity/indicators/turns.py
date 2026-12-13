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

from ..utils.fractals import extreme
from ..utils.state import Restorable
from .conformal import ConformalClasses, OnlineConformal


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
    #: The break being followed: +1 above a high, -1 below a low, 0 for none.
    #: **This lived in a strategy until it was tested.** The argument for
    #: putting it there was that "the break I am watching" is a decision
    #: rather than a measurement - but it is set on every break, and a break
    #: is a function of the confirmed pivots and two closes, so two watchers
    #: fed one series cannot disagree. Measured: 0 disagreements in 4,000
    #: bars. A reading every reader shares is an indicator's.
    break_side: int = 0
    break_level: float = math.nan
    #: Price has come back within `near` of the level without closing through.
    returned: bool = False
    #: Bars seen, which every duration below is measured against. The clock
    #: domain is the one addition here that **cannot** be an amplitude
    #: restatement: `topology-restates-volatility` nulled levels, ranges and
    #: shapes because they came back as volatility wearing other clothes, and
    #: a bar count has no price units to inherit.
    bars: int = 0
    #: The bar each confirmed pivot sits on, not the bar it was published on.
    last_high_at: int = -1
    prev_high_at: int = -1
    last_low_at: int = -1
    prev_low_at: int = -1
    break_at: int = -1
    #: Consecutive pivots agreeing with the ordering in force, counted once
    #: per bar whichever side confirmed, with `sense` the direction they
    #: agree on: +1 rising, -1 falling, 0 none in force. `reading` collapses
    #: this to one word; the count is strictly more.
    run: int = 0
    sense: int = 0
    #: One pivot type's own progression, and the way it is going. A fourth
    #: consecutive lower high is `high_run=4, high_sense=-1`. Separate from
    #: `run` because they answer different questions: `run` asks whether the
    #: structure agrees with itself, these ask how far one side has extended.
    high_run: int = 0
    high_sense: int = 0
    low_run: int = 0
    low_sense: int = 0
    #: The `reading` in force and the bars it has held, which is the third
    #: domain again - a duration, not an ordinal and not a price. Reset on any
    #: change of reading, including to `""`.
    ordering: str = ""
    held: int = 0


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

    def __init__(
        self,
        left: int = 3,
        right: int = 3,
        near: float = 0.25,
        scale: int = 14,
        horizon: int = 16,
        target: float = 0.1,
    ) -> None:
        super().__init__(params=[left, right, near, scale, horizon, target])
        if left < 1 or right < 1:
            raise ValueError(f"left={left} right={right}: a pivot needs a bar each side")
        if near <= 0.0:
            # **A zero tolerance makes `flip` unreachable, which is how this
            # was found.** The first version tested `(close - level) * side
            # <= 0` after an earlier branch had already returned on `< 0`, so
            # the band was the single point `== 0`: a close exactly on the
            # level to the floating-point bit. `flip` fired 0 times in 4,000
            # bars, and it was the default outcome of the rule reading it.
            raise ValueError(f"near={near}: a flip needs a band, and 0 makes one unreachable")
        self.left = left
        self.right = right
        self.near = near
        self.scale = scale
        self.horizon = horizon
        #: **The stop distance, calibrated rather than chosen.** Scored in
        #: mean-true-range units so the band transfers across regimes, and
        #: adaptive so it survives the volatility clustering that breaks
        #: plain conformal. `risk-vol-is-not-the-stop-distance` is the mess
        #: that follows from a stop nobody calibrated.
        self._target = target
        self.excursion = OnlineConformal(target=target, window=250)
        #: A set over the verdict, so "I do not know" is sayable.
        self.verdicts = ConformalClasses(classes=("trap", "flip", "holding"), target=target)
        #: Exactly the bars a candidate and its two shoulders occupy. The
        #: candidate sits at index `right` from the end once the deque is
        #: full, which is what makes the check a slice rather than a search.
        self._highs: deque[float] = deque(maxlen=left + right + 1)
        self._lows: deque[float] = deque(maxlen=left + right + 1)
        #: True ranges, for the only distance this class needs: how close to
        #: a broken level counts as back at it. Bounded by a parameter, so it
        #: is not persisted either - see `Swings`.
        self._ranges: deque[float] = deque(maxlen=scale)
        self._previous = math.nan
        #: Breaks whose adverse excursion is still being measured, as
        #: `[side, entry, worst, bars_left]`. At most one per break and a
        #: break replaces the last, so this is bounded by the horizon.
        self._pending: deque[list[float]] = deque(maxlen=max(4, horizon))
        #: What a restart must not lose. The windows above are not in it.
        self.swings = Swings()

    def handle_bar(self, bar: Bar) -> None:
        self.update_raw(float(bar.high), float(bar.low), float(bar.close))

    def update_raw(self, high: float, low: float, close: float) -> None:
        """**The close is required, and was not here at first.**

        A pivot is made of highs and lows, so this took only those - and then
        a rule that wanted to name a break had to hold the previous close
        itself and call a module function with it. The break is a crossing of
        a confirmed level by a close, so the class that confirms the level is
        where the crossing belongs.
        """
        self._set_has_inputs(True)
        self.swings.bars += 1
        now = self.reading
        if now == self.swings.ordering:
            self.swings.held += 1
        else:
            self.swings.ordering, self.swings.held = now, 1
        previous, self._previous = self._previous, close
        if not math.isnan(previous):
            self._ranges.append(max(high, previous) - min(low, previous))
        self._highs.append(high)
        self._lows.append(low)
        self._measure(high, low)
        self._follow(close)
        if len(self._highs) < self._highs.maxlen:
            return

        # The candidate is the middle bar, not the newest one. Reading the
        # newest would be the lookahead this class exists to avoid: it has no
        # right-hand shoulder yet, so nothing has confirmed it. `extreme`
        # locates that middle bar from `left`/`right` itself, which is why
        # there is no index here any more.
        highs, lows = list(self._highs), list(self._lows)
        # The candidate's own bar, not this one: `right` bars ago. A duration
        # stamped with the publication bar would make every leg `right` bars
        # too long and the two errors would not cancel.
        at = self.swings.bars - self.right
        # **`strict=False` is what this class was measured with**, not a
        # default taken from the primitive. The old test here was
        # `all(h <= candidate)`, which allows an equal shoulder, and an equal
        # high is the double top `equal_highs` reports rather than noise to
        # exclude. `facts/structure.Fold` uses the strict arm, and the two
        # being different is deliberate - see `utils/fractals.py`.
        peak = extreme(highs, self.left, self.right, high=True, strict=False)
        rose_high = rose_low = 0
        if peak is not None:
            was = self.swings.last_high
            self.swings.prev_high, self.swings.last_high = was, peak
            self.swings.prev_high_at, self.swings.last_high_at = self.swings.last_high_at, at
            rose_high = _step(peak, was)
            self.swings.high_run, self.swings.high_sense = _extend(
                self.swings.high_run, self.swings.high_sense, rose_high
            )
        trough = extreme(lows, self.left, self.right, high=False, strict=False)
        if trough is not None:
            was = self.swings.last_low
            self.swings.prev_low, self.swings.last_low = was, trough
            self.swings.prev_low_at, self.swings.last_low_at = self.swings.last_low_at, at
            rose_low = _step(trough, was)
            self.swings.low_run, self.swings.low_sense = _extend(
                self.swings.low_run, self.swings.low_sense, rose_low
            )
        # **One fold per bar, not one per pivot.** A single bar can confirm a
        # high and a low - a wide bar whose middle is both the local extreme of
        # the highs and of the lows - and incrementing inside each block
        # counted that bar twice, so a run of 13 higher highs read as 25.
        seen = ((rose_high, peak), (rose_low, trough))
        fired = [step for step, confirmed in seen if confirmed is not None]
        if fired:
            agreed = fired[0] if all(step == fired[0] for step in fired) else 0
            self.swings.run, self.swings.sense = _extend(self.swings.run, self.swings.sense, agreed)
        if not math.isnan(self.swings.prev_high) and not math.isnan(self.swings.prev_low):
            self._set_initialized(True)
        if broke_up(self.swings.last_high, previous, close):
            self._watch(1, self.swings.last_high)
            self._open(1, close)
        elif broke_down(self.swings.last_low, previous, close):
            self._watch(-1, self.swings.last_low)
            self._open(-1, close)
        else:
            return
        # A break made on this bar is in force on this bar, so it reads
        # `holding` rather than `""`. `_follow` ran before the pivots moved,
        # which is what lets one bar resolve the previous break and make a
        # new one - but it cannot see a break it has not detected yet, and
        # leaving `""` here would say "no break being followed" on the very
        # bar one started. A caller merging the two takes the breakout entry
        # believing it took the pullback.
        if not self._outcome:
            self._outcome = "holding"

    @property
    def atr(self) -> float:
        """Mean true range over `scale` bars: the unit every distance here is
        quoted in, so a band fitted in one regime means something in the
        next."""
        if not self._ranges:
            return math.nan
        return sum(self._ranges) / len(self._ranges)

    @property
    def stop(self) -> float:
        """**The calibrated stop distance in price, or `nan` before ready.**

        The conformal band on adverse excursion, converted back out of
        true-range units. A rule placing its stop here is saying "cover
        `1 - target` of what has historically gone against this signal",
        which is a statement with a measured coverage rather than a chosen
        multiple.

        **It is not an edge and must not be read as one.** A band can be
        perfectly calibrated and the trade still lose: it says how far price
        goes against the signal, never whether the signal pays. The control
        that matters is a **distance-matched** fixed stop - compare this
        against a constant stop at the same median distance, not against the
        default multiple, because `a-return-rate-is-geometry` is exactly that
        trap: a distance-matched placebo reproduced the effect.
        """
        band, atr = self.excursion.band, self.atr
        if math.isnan(band) or math.isnan(atr):
            return math.nan
        return band * atr

    @property
    def possible(self) -> frozenset[str]:
        """The verdicts the data admits for the ordering now in force.

        A singleton is an unambiguous reading. The full set is the honest
        statement that nothing is established, which the single-valued
        `outcome` cannot say - and the case a rule should stand down on.
        Empty means not yet calibrated, which is a third thing again.
        """
        return self.verdicts.predict(self.reading or "unordered")

    def _open(self, side: int, entry: float) -> None:
        """Start measuring what goes against a break taken at `entry`.

        The ATR is kept with the row because the excursion is normalised by the
        volatility **at the signal**, not at completion. See `_measure`.
        """
        if self.horizon > 0:
            self._pending.append([float(side), entry, 0.0, float(self.horizon), self.atr])

    def _measure(self, high: float, low: float) -> None:
        """Advance every open excursion by one bar and retire the finished.

        **The excursion is only known `horizon` bars after the signal**, so
        the calibration set is always that stale and the band a rule reads
        was fitted without any bar it is about to act on. Feeding a bar's own
        excursion back before acting is the `a-centred-smoother` defect:
        t=56.6 with the future and t=0.0 without.

        **The denominator is the ATR at the signal, not at completion**, and
        it was the completion one until it was measured. `excursion_price`
        returns `band * self.atr` - the ATR *now* - so a band fitted on scores
        divided by each excursion's completion ATR was being consumed in a
        different volatility than it was fitted in.

        That cost 6.4 points of coverage. Over five feeds at 1h, 2,406 scored
        excursions: the shipped pair covered **83.62%** against its claimed
        90%, and matching the units gives **90.11%**. A stop breaching 16.4%
        of the time while its band says 10% is the dangerous shape, because it
        reads as calibrated.

        **Neither convention looks wrong measured in its own units** - both
        come back at 90.1%, because the adaptation drives alpha until they do.
        Only the cross shows it. A calibration checked in the units it was
        fitted in will always look fine.

        The two ATRs are far apart often enough for this to matter: the ratio
        atr(completion)/atr(signal) has a median of 1.06 but a p10 of 0.55 and
        a p90 of 2.19, with 65.5% of excursions differing by more than 25%.
        The median sits on 1.0 at 15m and 1d too, so neither convention is
        biased; what shrinks with the bar is the spread, and the share
        differing by more than 25% falls 57.6% (15m), 65.5% (1h), 38.6% (1d).
        Those three reads are nested calendar windows rather than one period
        seen three ways, so read the ordering and not the trend.

        The signal is also the only one of the two that is knowable when the
        decision is made.
        """
        for row in self._pending:
            side, entry = row[0], row[1]
            against = (entry - low) if side > 0 else (high - entry)
            row[2] = max(row[2], against)
            row[3] -= 1.0
        while self._pending and self._pending[0][3] <= 0.0:
            done = self._pending.popleft()
            at_signal = done[4]
            if not math.isnan(at_signal) and at_signal > 0.0:
                self.excursion.observe(done[2] / at_signal)

    @property
    def band(self) -> float:
        """The tolerance in price, `near` times the mean true range."""
        if not self._ranges:
            return math.nan
        return self.near * (sum(self._ranges) / len(self._ranges))

    def _watch(self, side: int, level: float) -> None:
        """Follow a new break. It replaces the old: the question is about the
        most recent break, not a backlog."""
        self.swings.break_side = side
        self.swings.break_level = level
        self.swings.break_at = self.swings.bars
        self.swings.returned = False
        #: The ordering in force at the break, so the verdict is scored
        #: against what was known then.
        self._context = self.reading or "unordered"

    def _follow(self, close: float) -> None:
        """Set `outcome` for this bar, before the pivots move.

        Run first so a bar that resolves one break and makes another reports
        the resolution. Resolving on the bar that broke the other way would
        name a verdict on a level no longer being followed.
        """
        self._outcome = ""
        swings, band = self.swings, self.band
        if swings.break_side == 0 or math.isnan(swings.break_level) or math.isnan(band):
            return
        beyond = (close - swings.break_level) * swings.break_side
        if beyond < -band:
            swings.break_side = 0
            self._outcome = "trap"
        elif swings.returned:
            swings.break_side = 0
            self._outcome = "flip"
        else:
            if beyond <= band:
                swings.returned = True
            self._outcome = "holding"
        # Learn from the verdict against the ordering that was in force when
        # the break happened, not the one in force now - `reading` may have
        # moved since, and conditioning on the later value would be scoring
        # the set against information it did not have.
        self.verdicts.observe(self._context, self._outcome)

    # ---- the clock domain ----
    #
    # Named as `nautilus_trader.indicators.trend.Swings` names them, so a
    # reader who knows that class is not surprised here. **Its algorithm is
    # not reusable**, which was checked rather than assumed: fed a new high
    # with no bars after it, it reports `high_price` for that bar
    # immediately. That is the un-reporting this class exists to avoid - a
    # high that is an extreme until a higher bar arrives, so a rule gets a
    # different answer for the same bar depending when it asked, and gets the
    # flattering one in a backtest. The vocabulary is worth borrowing; the
    # absence of a confirmation lag is the whole disagreement.

    @property
    def since_high(self) -> int:
        """Bars since the last confirmed high *occurred*, -1 if none."""
        if self.swings.last_high_at < 0:
            return -1
        return self.swings.bars - self.swings.last_high_at

    @property
    def since_low(self) -> int:
        """Bars since the last confirmed low occurred, -1 if none."""
        if self.swings.last_low_at < 0:
            return -1
        return self.swings.bars - self.swings.last_low_at

    @property
    def duration(self) -> int:
        """Bars in the current leg: from the later of the two last pivots."""
        latest = max(self.swings.last_high_at, self.swings.last_low_at)
        return -1 if latest < 0 else self.swings.bars - latest

    @property
    def high_duration(self) -> int:
        """Bars between the last two confirmed highs, -1 if unknown."""
        if self.swings.prev_high_at < 0:
            return -1
        return self.swings.last_high_at - self.swings.prev_high_at

    @property
    def low_duration(self) -> int:
        """Bars between the last two confirmed lows, -1 if unknown."""
        if self.swings.prev_low_at < 0:
            return -1
        return self.swings.last_low_at - self.swings.prev_low_at

    @property
    def stretching(self) -> float:
        """The ratio of the last leg's duration to the one before it.

        Above 1 the swings are taking longer, below 1 they are quickening.
        A ratio, so it carries no price units and cannot be the volatility
        restatement that nulled the range measures.
        """
        a, b = self.high_duration, self.low_duration
        if a <= 0 or b <= 0:
            return math.nan
        return a / b

    @property
    def since_break(self) -> int:
        """Bars since the break being followed, -1 if none. **Time-to-verdict
        is this value when `outcome` turns to `trap` or `flip`**, which is the
        measurement a rule needs to know how long to wait before standing
        down - and is not derivable from price."""
        if self.swings.break_at < 0 or self.swings.break_side == 0:
            return -1
        return self.swings.bars - self.swings.break_at

    # ---- scale-free and ordinal ----

    @property
    def depth(self) -> float:
        """Where the last close sits in the last leg: 0 at the low, 1 at the
        high. **A fraction has no units to inherit from volatility**, which
        is what makes it a different measurement from the leg's size rather
        than the same one divided through."""
        hi, lo = self.swings.last_high, self.swings.last_low
        if math.isnan(hi) or math.isnan(lo) or hi <= lo or math.isnan(self._previous):
            return math.nan
        return (self._previous - lo) / (hi - lo)

    @property
    def run(self) -> int:
        """Consecutive pivots agreeing with the ordering, either side counting
        and one bar counting once. Ordinal, so neither a price nor a time.

        Symmetric: a falling structure runs up exactly as a rising one does,
        and `sense` says which. `0` means no ordering is in force, which
        includes an equal high or low.
        """
        return self.swings.run

    @property
    def sense(self) -> int:
        """The direction `run` is counting: +1 rising, -1 falling, 0 none."""
        return self.swings.sense

    @property
    def high_run(self) -> int:
        """Consecutive highs moving one way, with `high_sense` the way.

        Distinct from `run`, which asks whether the two sides agree. A market
        making higher highs against flat lows has `high_run` extending and
        `run` at 0, and the pair says "one side is extending, the structure
        does not agree" - which `reading` calls `broadening` and neither
        counter says alone.
        """
        return self.swings.high_run

    @property
    def high_sense(self) -> int:
        return self.swings.high_sense

    @property
    def low_run(self) -> int:
        """The mirror of `high_run`, for the lows."""
        return self.swings.low_run

    @property
    def low_sense(self) -> int:
        return self.swings.low_sense

    @property
    def held(self) -> int:
        """Bars the current `reading` has been in force, counting this one.

        The duration domain rather than the ordinal one: `run` counts pivots
        and this counts bars, so a long `run` of quick pivots and a short one
        that has stood for a hundred bars are different states and read
        differently here. Resets on any change of reading, `""` included.
        """
        return self.swings.held

    @property
    def equal_highs(self) -> bool:
        """The last two highs within a band of each other: a double top. Free
        now that the band exists, and the vocabulary a trader already has."""
        return self._equal(self.swings.last_high, self.swings.prev_high)

    @property
    def equal_lows(self) -> bool:
        """The mirror: a double bottom."""
        return self._equal(self.swings.last_low, self.swings.prev_low)

    def _equal(self, a: float, b: float) -> bool:
        band = self.band
        if math.isnan(a) or math.isnan(b) or math.isnan(band):
            return False
        return abs(a - b) < band

    @property
    def outcome(self) -> str:
        """`trap`, `flip`, `holding`, or `""` for no break being followed.

        **`""` is not "nothing happened".** It covers both no break under
        watch and, after a verdict, that the verdict was already given. A
        caller merging `""` with `holding` takes the breakout entry while
        believing it took the pullback: the breakout's price at the pullback's
        risk budget.
        """
        return getattr(self, "_outcome", "")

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
        """A reset instance answers like a fresh one, calibration included.

        The two conformal components are rebuilt rather than kept. Keeping
        them would make `reset()` mean "forget the structure, remember the
        distribution", so an uninterrupted run and a reset-then-replayed run
        would disagree on every band while agreeing on every pivot - and the
        disagreement would be invisible, because a band is a number nobody
        can check by eye.

        The cost is real and is the reason to say it out loud: `excursion`
        needs 250 observations to refill its window, so a reset mid-session
        widens the band until it does. `reset()` is not on the restart path -
        `Restorable` is - so this is paid by a caller who asked to start over.
        """
        self._highs.clear()
        self._lows.clear()
        self._ranges.clear()
        self._pending.clear()
        self._previous = math.nan
        self._outcome = ""
        self._context = "unordered"
        self.swings = Swings()
        self.excursion = OnlineConformal(target=self._target, window=250)
        self.verdicts = ConformalClasses(classes=("trap", "flip", "holding"), target=self._target)


def _step(now: float, before: float) -> int:
    """Which way one pivot moved against the last of its kind.

    `0` for the first of a kind, where `before` is NaN, and for an equal
    pivot - a double top is neither higher nor lower, and calling it either
    would start a run on a level that did not move.
    """
    if math.isnan(before) or now == before:
        return 0
    return 1 if now > before else -1


def _extend(run: int, sense: int, step: int) -> tuple[int, int]:
    """A run and its direction, given this step.

    `0` ends a run rather than restarting it at 1: one pivot that agrees with
    nothing is not a run of one, and a caller gating on `run >= 1` would
    otherwise fire on a double top.
    """
    if step == 0:
        return 0, 0
    if step == sense:
        return run + 1, sense
    return 1, step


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
