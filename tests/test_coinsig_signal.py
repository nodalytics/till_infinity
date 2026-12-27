"""`coinsig`'s 72-hour range break: what it reads, and what it must not."""

from __future__ import annotations

from _coinsig_kit import broken, ranged

from till_infinity.strategies.coinsig._signal import side


def cols(rows):
    return [r[1] for r in rows], [r[2] for r in rows], [r[3] for r in rows]


def test_a_close_through_the_range_is_a_break_and_one_inside_is_not():
    """The control is the range itself: 100 hours inside it give 0 on every hour, so a +1 or
    -1 below is the break and not a rule that always fires."""
    rows = ranged()
    assert all(side(*cols(rows[: k + 1])) == 0 for k in range(len(rows)))
    assert side(*cols(broken(1)[:101])) == 1
    assert side(*cols(broken(-1)[:101])) == -1


def test_the_breaking_bar_does_not_count_its_own_high():
    """Reading the last bar's own high would make a close above the range impossible, and one
    at its high a break: the signal would fire on the wrong bars and never on the right one."""
    rows = ranged()
    rows.append((100.0, 110.0, 99.0, 103.0, 10.0))
    assert side(*cols(rows)) == 1
    rows[-1] = (100.0, 110.0, 99.0, 102.0, 10.0)
    assert side(*cols(rows)) == 0


def test_too_little_history_reads_nothing():
    """71 bars of history cannot hold a 72-hour range; a break read off them is a shorter rule."""
    rows = broken(1, after=71)[:72]
    assert side(*cols(rows)) == 0
    assert side(*cols(rows), lookback=70) == 1
