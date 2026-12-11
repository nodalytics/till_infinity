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
from till_infinity.strategies.watching import BreakWatch


def feed(indicator: TurningPoints, bars: list[tuple[float, float]]) -> None:
    for high, low in bars:
        indicator.update_raw(float(high), float(low))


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
    the persisted state deliberately, and these four floats are what a restart
    must not lose."""
    import dataclasses
    import pickle

    m = TurningPoints(left=3, right=3)
    feed(m, PEAKS)
    back = pickle.loads(pickle.dumps(m.swings))
    for field in dataclasses.fields(m.swings):
        mine, theirs = getattr(m.swings, field.name), getattr(back, field.name)
        assert (math.isnan(mine) and math.isnan(theirs)) or mine == theirs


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


def test_the_watch_belongs_to_a_strategy_and_not_the_indicator():
    """**Two rules on one feed share the measurement and not the decision.**
    They may have entered on different breaks, and a watch on the indicator
    would have each seeing the other's."""
    m = warmed()
    assert not hasattr(m, "follow_through"), "the indicator must not hold a watch"
    first, second = BreakWatch(), BreakWatch()
    first.watch(1, m.swings.last_high)
    assert second.follow_through(0.0) == "", "an untouched watch is watching nothing"
    assert first.follow_through(m.swings.last_high + 1.0) == "holding"


def test_a_break_that_closes_back_through_is_a_trap():
    """**The false break.** Whoever entered on it is offside and must exit,
    which adds to the move against them - but it runs counter to the larger
    trend, so the momentum behind it is weak."""
    m = warmed()
    level = m.swings.last_high
    watch = BreakWatch()
    watch.watch(1, level)
    assert watch.follow_through(level - 1.0) == "trap"


def test_a_break_that_returns_and_holds_is_a_flip():
    """The level that was supply is demand now. Momentum and entry are both
    decent, and the stop is defined by the level rather than chosen."""
    m = warmed()
    level = m.swings.last_high
    watch = BreakWatch()
    watch.watch(1, level)
    assert watch.follow_through(level + 3.0) == "holding"
    assert watch.follow_through(level) == "holding", "touching it is not yet holding it"
    assert watch.follow_through(level + 1.0) == "flip"


def test_an_undecided_break_is_not_reported_as_nothing():
    """**The one a caller must not merge.** `holding` says the verdict is not
    in; `""` says no break is being watched. Treating them alike takes the
    breakout entry while believing it took the pullback."""
    m = warmed()
    watch = BreakWatch()
    assert watch.follow_through(100.0) == "", "no break under watch"
    watch.watch(1, m.swings.last_high)
    assert watch.follow_through(m.swings.last_high + 3.0) == "holding", "verdict not in"


def test_a_verdict_is_delivered_once():
    """A trap that kept reporting itself would have a rule entering on every
    bar of the move it describes."""
    m = warmed()
    level = m.swings.last_high
    watch = BreakWatch()
    watch.watch(1, level)
    assert watch.follow_through(level - 1.0) == "trap"
    assert watch.follow_through(level - 2.0) == "", "the verdict is in; stop repeating it"
