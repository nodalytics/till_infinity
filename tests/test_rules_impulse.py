"""The two conditional gates: what each refuses, and what neither claims to fix.

A band touch says price is extreme, not that it is turning. These pin the parts
a measurement cannot: that a warming filter refuses nothing, that one touch
yields at most one entry, and that an arm expires rather than firing later.
"""

from __future__ import annotations

import math

import pytest

from till_infinity.strategies._impulse import Impulse, Reentry


def test_a_reading_is_absent_until_the_span_has_arrived() -> None:
    """A filter that scored early would score on a shorter span than configured."""
    imp = Impulse(span=5)
    for close in (100.0, 101.0, 102.0):
        imp.observe(close)
        assert not imp.ready
        assert math.isnan(imp.reading(1.0))
    for close in (103.0, 104.0, 105.0):
        imp.observe(close)
    assert imp.ready
    assert imp.reading(1.0) == pytest.approx(5.0)


def test_a_warming_filter_refuses_nothing() -> None:
    """The alternative blocks every trade until the deque fills, silently."""
    imp = Impulse(span=5)
    imp.observe(100.0)
    assert not imp.pushes(1, 1.0, 0.5)
    assert not imp.pushes(-1, 1.0, 0.5)


def test_a_zero_limit_is_off_rather_than_strict() -> None:
    """Zero is the documented off switch, so it must not refuse everything."""
    imp = Impulse(span=2)
    for close in (100.0, 99.0, 90.0):
        imp.observe(close)
    assert imp.reading(1.0) < 0.0
    assert not imp.pushes(1, 1.0, 0.0)


def test_only_the_side_the_impulse_pushes_against_is_refused() -> None:
    """A fall pushes against a long fade and is the short fade's own direction."""
    falling = Impulse(span=2)
    for close in (100.0, 99.0, 98.0):
        falling.observe(close)
    assert falling.reading(1.0) == pytest.approx(-2.0)
    assert falling.pushes(1, 1.0, 1.5)
    assert not falling.pushes(-1, 1.0, 1.5)

    rising = Impulse(span=2)
    for close in (100.0, 101.0, 102.0):
        rising.observe(close)
    assert rising.pushes(-1, 1.0, 1.5)
    assert not rising.pushes(1, 1.0, 1.5)


def test_a_bigger_sigma_makes_the_same_move_smaller() -> None:
    """The reading is in the band's units, so the limit means one thing."""
    imp = Impulse(span=2)
    for close in (100.0, 99.0, 98.0):
        imp.observe(close)
    assert imp.reading(1.0) == pytest.approx(-2.0)
    assert imp.reading(2.0) == pytest.approx(-1.0)
    assert not imp.pushes(1, 2.0, 1.5)


def test_an_absent_sigma_is_not_a_refusal() -> None:
    """A zero sigma is a dead market, not a reason to call every fade pushed."""
    imp = Impulse(span=2)
    for close in (100.0, 99.0, 98.0):
        imp.observe(close)
    assert math.isnan(imp.reading(0.0))
    assert not imp.pushes(1, 0.0, 1.5)


def test_a_reentry_fires_only_once_price_is_back_inside() -> None:
    """The whole point: the turn observed, not the touch predicted."""
    arm = Reentry(patience=20)
    arm.arm(1)
    assert arm.armed == 1
    assert arm.fires(inside=False) == 0
    assert arm.fires(inside=False) == 0
    assert arm.fires(inside=True) == 1


def test_one_touch_yields_at_most_one_entry() -> None:
    """Without disarming, every later inside bar would re-fire the same touch."""
    arm = Reentry(patience=20)
    arm.arm(-1)
    assert arm.fires(inside=True) == -1
    assert arm.armed == 0
    assert arm.fires(inside=True) == 0


def test_an_arm_expires_rather_than_waiting_for_a_break_to_return() -> None:
    """A break that never comes back must not leave a trade pending."""
    arm = Reentry(patience=3)
    arm.arm(1)
    for _ in range(3):
        assert arm.fires(inside=False) == 0
    assert arm.armed == 0
    assert arm.fires(inside=True) == 0


def test_a_fresh_touch_restarts_the_clock() -> None:
    """A still-extended market is re-arming, not running down an old count."""
    arm = Reentry(patience=3)
    arm.arm(1)
    assert arm.fires(inside=False) == 0
    arm.arm(1)
    assert arm.fires(inside=False) == 0
    assert arm.fires(inside=False) == 0
    assert arm.armed == 1


def test_a_reset_drops_the_arm_and_the_closes() -> None:
    """A restart must not fire a touch from before it."""
    imp = Impulse(span=2)
    for close in (100.0, 99.0, 98.0):
        imp.observe(close)
    imp.reset()
    assert not imp.ready

    arm = Reentry()
    arm.arm(1)
    arm.reset()
    assert arm.armed == 0
    assert arm.fires(inside=True) == 0


@pytest.mark.parametrize("span", [0, -1])
def test_a_span_below_one_bar_is_refused(span: int) -> None:
    with pytest.raises(ValueError, match="positive number of bars"):
        Impulse(span=span)


@pytest.mark.parametrize("patience", [0, -1])
def test_a_patience_below_one_bar_is_refused(patience: int) -> None:
    with pytest.raises(ValueError, match="positive number of bars"):
        Reentry(patience=patience)


def test_a_nan_close_is_dropped_rather_than_poisoning_the_span() -> None:
    """One `nan` would otherwise make every later reading `nan`."""
    imp = Impulse(span=2)
    for close in (100.0, float("nan"), 99.0, 98.0):
        imp.observe(close)
    assert imp.ready
    assert imp.reading(1.0) == pytest.approx(-2.0)
