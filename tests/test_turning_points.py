"""Confirmed swing pivots, and the lookahead they exist to avoid.

The whole value of this indicator is the lag: a pivot is silent until the
bars that confirm it have closed. A version that marked an extreme as it
happened would un-mark it later, and a rule reading it would get a different
answer for the same bar depending on when it asked.
"""

from __future__ import annotations

import math

import pytest

from till_infinity.indicators.turns import TurningPoints, broke_down, broke_up, classify


def feed(indicator: TurningPoints, bars: list[tuple[float, float]]) -> None:
    """The close defaults to the midpoint, so a fixture written as highs and
    lows still drives the break logic without naming a close per bar."""
    for high, low in bars:
        indicator.update_raw(float(high), float(low), (float(high) + float(low)) / 2.0)


#: A clean swing high at index 3 (15) and a higher one at index 9 (18), each
#: with three lower bars either side.
PEAKS = [
    (10, 9),
    (11, 10),
    (12, 11),
    (15, 14),
    (12, 11),
    (11, 10),
    (10, 9),
    (13, 12),
    (14, 13),
    (18, 17),
    (14, 13),
    (13, 12),
    (12, 11),
]


def test_a_pivot_is_silent_until_its_right_shoulder_closes():
    """**The lookahead this class exists to avoid.** At the bar of the peak
    itself nothing is confirmed: the bars that prove it is a peak have not
    happened. Reading a high here would be reading the future."""
    m = TurningPoints(left=3, right=3)
    feed(m, PEAKS[:4])  # through the peak bar itself
    assert math.isnan(m.swings.last_high), "a peak cannot be known on its own bar"

    feed(m, PEAKS[4:7])  # the three bars that confirm it
    assert m.swings.last_high == 15.0


def test_the_previous_pivot_is_kept_so_the_pair_can_be_compared():
    """One pivot answers nothing. `higher_high` is a question about two."""
    m = TurningPoints(left=3, right=3)
    feed(m, PEAKS)
    assert m.swings.last_high == 18.0
    assert m.swings.prev_high == 15.0
    assert m.higher_high is True


def test_a_lower_high_reads_false_rather_than_raising():
    m = TurningPoints(left=3, right=3)
    feed(m, [(h, low) for h, low in reversed(PEAKS)])
    assert m.higher_high is False


def test_nothing_is_claimed_before_two_pivots_exist():
    """**The control.** A single confirmed high must not read as a higher
    high against an absent one - that is how a fresh desk would trade its
    first swing as a breakout."""
    m = TurningPoints(left=3, right=3)
    feed(m, PEAKS[:7])
    assert not math.isnan(m.swings.last_high)
    assert math.isnan(m.swings.prev_high)
    assert m.higher_high is False


@pytest.mark.parametrize(
    ("previous_close", "close", "expected"),
    [
        (99.0, 101.0, True),  # crossed this bar
        (101.0, 102.0, False),  # already above: a trend, not a break
        (99.0, 99.5, False),  # still below
        (100.0, 101.0, True),  # at the level, then through it
    ],
)
def test_a_break_is_the_crossing_and_not_the_level(previous_close, close, expected):
    """`close > last_high` alone is true on every bar of a trend, so a rule
    reading it enters repeatedly on one move."""
    assert broke_up(100.0, previous_close, close) is expected


def test_a_break_against_an_unknown_high_is_false():
    assert broke_up(math.nan, 99.0, 101.0) is False


def test_the_window_is_rebuilt_but_the_pivots_are_what_persist():
    """The deque bound is a constructor argument, which `restore_deque` cannot
    read from a `default_factory` - `restore-drops-deque-maxlen` is the record
    of a restored deque coming back unbounded. So the window is excluded from
    the persisted state deliberately, and what is in here is what a restart
    must not lose.

    Every field, not a list of them: the point is that adding one does not
    quietly escape the round trip. The NaN arm is because a float pivot starts
    as NaN and `nan != nan`; `ordering` is a string, so the comparison cannot
    assume a number."""
    import dataclasses
    import pickle

    m = TurningPoints(left=3, right=3)
    feed(m, PEAKS)
    back = pickle.loads(pickle.dumps(m.swings))
    for field in dataclasses.fields(m.swings):
        mine, theirs = getattr(m.swings, field.name), getattr(back, field.name)
        if isinstance(mine, float) and math.isnan(mine):
            assert isinstance(theirs, float), field.name
            assert math.isnan(theirs), field.name
        else:
            assert mine == theirs, field.name


def test_a_pivot_needs_a_bar_on_each_side():
    with pytest.raises(ValueError, match="a bar each side"):
        TurningPoints(left=0, right=3)


def warmed() -> TurningPoints:
    """Two confirmed highs and two confirmed lows, rising."""
    m = TurningPoints(left=3, right=3)
    feed(
        m,
        [
            (10, 9),
            (11, 10),
            (12, 11),
            (16, 15),
            (12, 11),
            (11, 10),
            (10, 8),
            (11, 9),
            (12, 10),
            (13, 11),
            (14, 12),
            (20, 19),
            (15, 14),
            (14, 13),
            (13, 12),
            (14, 13),
            (15, 14),
            (16, 15),
        ],
    )
    return m


def test_a_rising_sequence_reads_up_and_not_by_one_comparison():
    m = warmed()
    assert (m.higher_high, m.higher_low) == (True, True)
    assert (m.lower_high, m.lower_low) == (False, False)
    assert m.reading == "up"


def test_the_four_comparisons_are_each_their_own_question():
    """**`lower_high` is not `not higher_high`.** Before two pivots exist all
    four are false; a rule reading the negation would call an unwarmed desk a
    downtrend and trade its own warm-up."""
    fresh = TurningPoints(left=3, right=3)
    assert not any([fresh.higher_high, fresh.lower_high, fresh.higher_low, fresh.lower_low])
    assert fresh.reading == ""


def test_a_break_with_the_ordering_is_a_continuation():
    m = warmed()
    level = m.swings.last_high
    up = broke_up(level, level - 0.5, level + 0.5)
    assert classify(m.reading, up, False) == "continuation-up"


def test_a_break_against_the_ordering_is_a_reversal():
    """The second word is the direction of the break, never of what it
    reverses: this is price going *down* through a rising sequence's low."""
    m = warmed()
    low = m.swings.last_low
    down = broke_down(low, low + 0.5, low - 0.5)
    assert classify(m.reading, False, down) == "reversal-down"


def test_naming_a_break_needs_no_indicator_at_all():
    """**The reason `classify` is a function.** A rule can name a break from
    numbers it already holds, and every combination is checkable without a
    stream of bars - the same property that made `identity.residual`
    testable."""
    assert classify("up", True, False) == "continuation-up"
    assert classify("down", True, False) == "reversal-up"
    assert classify("down", False, True) == "continuation-down"
    assert classify("up", False, True) == "reversal-down"
    assert classify("", True, False) == "", "an ordering that says nothing names nothing"
    assert classify("broadening", True, False) == ""
    assert classify("up", False, False) == ""


def test_the_verdict_is_the_indicators_because_two_readers_cannot_disagree():
    """**This replaces a test that asserted the opposite.**

    The first version of this module kept the break under watch in a
    strategy-owned `BreakWatch`, and a test here asserted the indicator must
    *not* hold one - pinning that choice rather than checking it. It is
    wrong: the watch is set on every break, and a break is a function of the
    confirmed pivots and two closes, so two readers fed one series get the
    same answer. Measured at 0 disagreements over 4,000 bars.
    """
    a, b = TurningPoints(left=3, right=3), TurningPoints(left=3, right=3)
    for high, low in PEAKS * 6:
        close = (high + low) / 2.0
        a.update_raw(float(high), float(low), close)
        b.update_raw(float(high), float(low), close)
        assert a.outcome == b.outcome, "two readers of one series must agree"
    assert hasattr(a, "outcome"), "the verdict is a reading, so it lives here"


def test_a_break_that_closes_back_through_is_a_trap():
    """**The false break.** Whoever entered on it is offside and must exit,
    which adds to the move against them - but it runs counter to the larger
    trend, so the momentum behind it is weak."""
    m = warmed()
    level = m.swings.last_high
    m.update_raw(level + 5.0, level + 4.0, level + 4.5)
    assert m.swings.break_side == 1, "the close went through the high"
    m.update_raw(level, level - 9.0, level - 8.0)
    assert m.outcome == "trap"


def test_a_break_that_returns_and_holds_is_a_flip():
    """The level that was supply is demand now. Momentum and entry are both
    decent, and the stop is defined by the level rather than chosen."""
    m = warmed()
    level = m.swings.last_high
    m.update_raw(level + 9.0, level + 8.0, level + 8.0)
    assert m.outcome == "holding"
    # Back within the band without closing through it.
    m.update_raw(level + 1.0, level - 0.5, level + m.band / 2.0)
    assert m.outcome == "holding", "touching it is not yet holding it"
    m.update_raw(level + 9.0, level + 8.0, level + 8.0)
    assert m.outcome == "flip"


def test_a_zero_band_would_make_a_flip_unreachable():
    """**The defect this parameter exists because of.** The first version
    tested `(close - level) * side <= 0` after a branch had already returned
    on `< 0`, so the band was the single point `== 0` - a close exactly on
    the level to the floating-point bit. `flip` fired 0 times in 4,000 bars,
    and it was the default outcome of the rule reading it."""
    with pytest.raises(ValueError, match="unreachable"):
        TurningPoints(left=3, right=3, near=0.0)


def test_a_wider_band_trades_traps_for_flips():
    """Monotone in both directions, which is what a tolerance should do: a
    close just past the level stops counting as a failure and starts counting
    as a return."""
    import random

    random.seed(7)
    price, bars = 100.0, []
    for _ in range(1500):
        price += random.gauss(0, 0.3)
        bars.append((price + 0.2, price - 0.2, price))

    counts = {}
    for near in (0.05, 0.5):
        m = TurningPoints(left=3, right=3, near=near)
        tally = {"trap": 0, "flip": 0}
        for high, low, close in bars:
            m.update_raw(high, low, close)
            if m.outcome in tally:
                tally[m.outcome] += 1
        counts[near] = tally
    assert counts[0.05]["flip"] < counts[0.5]["flip"], "a wider band finds more flips"
    assert counts[0.05]["trap"] > counts[0.5]["trap"], "and fewer traps"


def test_an_undecided_break_is_not_reported_as_nothing():
    """**The one a caller must not merge.** `holding` says the verdict is not
    in; `""` says no break is being followed. Treating them alike takes the
    breakout entry while believing it took the pullback."""
    m = warmed()
    assert m.outcome == "", "no break being followed"
    level = m.swings.last_high
    m.update_raw(level + 9.0, level + 8.0, level + 8.0)
    assert m.outcome == "holding", "verdict not in"


def test_a_verdict_is_delivered_once():
    """A trap that kept reporting itself would have a rule entering on every
    bar of the move it describes."""
    m = warmed()
    level = m.swings.last_high
    m.update_raw(level + 5.0, level + 4.0, level + 4.5)
    m.update_raw(level, level - 9.0, level - 8.0)
    assert m.outcome == "trap"
    # Not `""`: this bar breaks the low in its turn, so a verdict on the new
    # break is correct. What must not happen is the trap reporting twice.
    m.update_raw(level - 8.0, level - 12.0, level - 11.0)
    assert m.outcome != "trap", "the verdict is in; stop repeating it"


def sawtooth(drift: float, amplitude: float = 20.0, pairs: int = 14):
    """Confirmable peaks and troughs that drift either way.

    A trough is only a local minimum if the *next* peak's low sits above it,
    so the retracement has to outrun the drift. Getting that wrong produces a
    falling series that confirms no lows at all - every `last_low` stays NaN,
    `reading` stays `""`, and the series looks like a bug in the indicator
    rather than a bug in the fixture.
    """
    assert amplitude > abs(drift) + 4.0, "the retracement must outrun the drift"
    bars = []
    for k in range(pairs):
        top = 200.0 + drift * k
        bars.append((top, top - 2.0, top - 1.0))
        bot = top - amplitude
        bars.append((bot + 2.0, bot, bot + 1.0))
    return bars


def drive(bars) -> TurningPoints:
    m = TurningPoints(left=1, right=1)
    for high, low, close in bars:
        m.update_raw(high, low, close)
    return m


class TestTheThreeRunMeasurements:
    """`run`, the per-side runs, and `held` answer three different questions.

    They were one field. It incremented on a confirmed high and again on a
    confirmed low, in both cases only when the new pivot was *higher* - so it
    counted rising pivots, twice per bar when both sides confirmed, under a
    docstring that claimed it counted pivots agreeing with the ordering.
    """

    def test_a_falling_structure_runs_as_far_as_a_rising_one(self):
        """The defect this is here for: the old counter read 25 going up and
        1 going down, on mirror-image structures of the same length. A rule
        gating on it would have been a long-only rule by accident."""
        up, down = drive(sawtooth(+6.0)), drive(sawtooth(-6.0))

        assert up.reading == "up"
        assert down.reading == "down"
        assert up.run == down.run, "a mirror structure must run the same distance"
        assert up.sense == 1
        assert down.sense == -1

    def test_one_bar_counts_once_however_many_sides_confirm(self):
        """An outside bar - the widest in its window - is both the highest
        high and the lowest low, so it confirms a pivot on each side. The old
        counter took two increments from it, which is where 13 higher highs
        reported 25."""
        m = drive(
            [
                (103.0, 102.0, 102.5),
                (110.0, 95.0, 100.0),
                (103.0, 102.0, 102.5),
                (112.0, 93.0, 100.0),
                (103.0, 102.0, 102.5),
            ]
        )

        assert m.high_run == 1, "the high extended once"
        assert m.low_run == 1, "and so did the low"
        assert m.high_sense == 1
        assert m.low_sense == -1
        assert m.run == 0, "but the two sides disagree, so no ordering is in force"
        assert m.reading == "broadening", "which is what that pair is called"

    def test_the_sides_count_separately_from_the_structure(self):
        """The pair carries what neither counter says alone: one side
        extending while the structure does not agree."""
        up = drive(sawtooth(+6.0))

        assert up.high_run >= 2, "higher highs"
        assert up.low_run >= 2, "and higher lows"
        assert up.high_sense == up.low_sense == 1
        assert up.run == up.high_run + up.low_run, "each pivot counted once, both sides"

    def test_an_equal_pivot_ends_a_run_rather_than_extending_it(self):
        """A double top is neither higher nor lower. Counting it either way
        would start a run on a level that did not move, and a caller gating on
        `run >= 1` would fire on it."""
        flat = drive(sawtooth(0.0))

        assert flat.reading == "", "equal highs and equal lows order nothing"
        assert flat.run == 0
        assert flat.high_run == 0
        assert flat.low_run == 0

    def test_held_counts_bars_and_run_counts_pivots(self):
        """Different domains, which is the reason both exist. `held` is a
        duration and cannot be a restatement of an amplitude."""
        up = drive(sawtooth(+6.0))

        assert up.held > 0
        assert up.held != up.run, "a duration and an ordinal are not the same number"
        assert up.held <= up.swings.bars

    def test_held_resets_when_the_reading_changes(self):
        m = TurningPoints(left=1, right=1)
        for high, low, close in sawtooth(+6.0):
            m.update_raw(high, low, close)
        rising, was = m.reading, m.held
        assert rising == "up"
        assert was > 1

        # Turn the structure over: lower highs and lower lows from here.
        for high, low, close in sawtooth(-6.0, pairs=6):
            m.update_raw(high, low, close)

        assert m.reading != rising, "the ordering changed"
        assert m.held < was, "so the duration started again"


def test_a_reset_forgets_the_calibration_as_well_as_the_structure():
    """`reset()` must answer like a fresh instance.

    Keeping the conformal state would make it mean "forget the structure,
    remember the distribution", so an uninterrupted run and a reset-then-
    replayed run would agree on every pivot and disagree on every band - and
    a band is a number nobody catches by eye.
    """
    m = TurningPoints(left=1, right=1)
    for high, low, close in sawtooth(+6.0):
        m.update_raw(high, low, close)

    fresh = TurningPoints(left=1, right=1)
    m.reset()

    assert m.run == fresh.run == 0
    assert m.held == fresh.held == 0
    assert m.excursion.ready == fresh.excursion.ready, "the window was emptied, not kept"
    assert m.excursion.state == fresh.excursion.state
    assert m.possible == fresh.possible, "and so were the verdicts"


class TestTheExcursionIsNormalisedAtTheSignal:
    """The denominator decides what a stop read off this band is worth.

    `excursion_price` returns `band * self.atr`, the ATR now, so the scores
    the band is a quantile of have to be in those same units. Dividing each
    excursion by the ATR at *completion* instead cost 6.4 points of coverage
    when measured - 83.62% against a claimed 90%, over 2,406 excursions on
    five feeds - and it cannot be caught by checking either convention in its
    own units, because the adaptation drives both to 90.1%.
    """

    def widening(self) -> list[tuple[float, float, float]]:
        """A drifting sawtooth whose amplitude trebles halfway through.

        `sawtooth` gives confirmable pivots with a drift, which is what
        produces a break at all - a steady rise confirms highs that price has
        already passed, so nothing ever crosses one. Trebling the amplitude
        moves the ATR a long way inside a pending window, which is what makes
        the two candidate denominators different numbers.
        """
        return sawtooth(6.0, amplitude=12.0, pairs=16) + sawtooth(6.0, amplitude=40.0, pairs=16)

    def test_the_signal_atr_travels_with_the_pending_row(self):
        """Five elements, the fifth being the ATR when the break was taken."""
        m = TurningPoints(left=1, right=1, horizon=10)
        for high, low, close in self.widening():
            m.update_raw(high, low, close)
            if m._pending:
                row = m._pending[0]
                assert len(row) == 5, "the signal ATR is not on the row"
                assert row[4] > 0.0 or math.isnan(row[4])
                break

    def test_the_score_uses_the_signal_atr_not_the_one_at_completion(self):
        """The numerator is computed independently of the score.

        Deriving the excursion back out of the score makes the check circular
        - it then holds for either denominator, which is how the first version
        of this test passed with the defect reintroduced. So the probe advances
        a copy of each retiring row from this bar's own high and low, and the
        score is compared against a numerator it had no part in producing.
        """
        scored: list[tuple[float, float, float, float]] = []

        class Probe(TurningPoints):
            def _measure(self, high: float, low: float) -> None:
                due = []
                for row in self._pending:
                    if row[3] - 1.0 > 0.0 or math.isnan(row[4]) or row[4] <= 0.0:
                        continue
                    against = (row[1] - low) if row[0] > 0 else (high - row[1])
                    due.append((max(row[2], against), row[4]))
                held = len(self.excursion._scores)
                at_completion = self.atr
                super()._measure(high, low)
                fresh = list(self.excursion._scores)[held:]
                for (raw, at_signal), score in zip(due, fresh, strict=False):
                    scored.append((score, raw, at_signal, at_completion))

        m = Probe(left=1, right=1, horizon=10)
        for high, low, close in self.widening():
            m.update_raw(high, low, close)

        assert scored, "no excursion retired, so the fixture produced no break"
        split = [row for row in scored if abs(row[2] - row[3]) > 1e-9]
        assert split, "the ATR never moved, so both denominators agree and this proves nothing"

        for score, raw, at_signal, at_completion in scored:
            assert score == pytest.approx(raw / at_signal), (
                f"score {score:.6f} is not the excursion {raw:.4f} over the signal "
                f"ATR {at_signal:.4f} ({raw / at_signal:.6f}); the ATR at completion "
                f"was {at_completion:.4f}, which would give {raw / at_completion:.6f}"
            )

    def test_a_signal_with_no_atr_yet_is_skipped_rather_than_scored(self):
        """A break inside the warm-up has no volatility unit to be quoted in.
        Scoring it against a later ATR would put one number from the warm-up
        into a band every subsequent stop is read off."""
        m = TurningPoints(left=1, right=1, horizon=2)
        m._pending.append([1.0, 100.0, 5.0, 0.0, math.nan])
        m._measure(101.0, 99.0)

        assert m.excursion.state.seen == 0, "a NaN denominator was scored"
