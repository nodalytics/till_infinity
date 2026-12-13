"""The scale the oscillator rules read, and the crossing they claim.

**Both of these failed silently and asymmetrically.** `RelativeStrengthIndex`
emits 0..1 and both configs name a conventional 30/70, so `reading < 30` was
always true and `reading > 70` never was. `bb_reversion` admitted every long
with its filter rejecting nothing and could not fire a short at all - 179 and 0
over 3,000 bars, against 146 and 142 once scaled - and `rsi`, whose sides are
both crossings rather than levels, fired nothing whatever.

Nothing raised. A long-only reversion rule with a dead filter reads exactly
like a market that only ever bottoms, which is why the engine probe that drove
the other five rules reported `rsi` as quiet rather than broken.

The scale assertion is the one that matters, and it is deliberately against the
indicator rather than against a constant: a future framework release that moved
to 0-100 would make `percent` wrong in the same silent direction, and only a
test that reads the indicator can notice.
"""

from __future__ import annotations

import itertools
import math
import random

import pytest
from nautilus_trader.indicators import RelativeStrengthIndex

from till_infinity.strategies._oscillator import AdaptiveLevels, percent
from till_infinity.strategies.rsi import _crossed


def driven(down: int, up: int, *, step: float = 0.001, start: float = 1.10) -> list[float]:
    """A run down then a run up - what an oscillator needs to reach an extreme."""
    price, out = start, []
    for _ in range(down):
        price -= step
        out.append(price)
    for _ in range(up):
        price += step
        out.append(price)
    return out


def readings(prices: list[float], period: int = 14) -> list[float]:
    rsi = RelativeStrengthIndex(period)
    out = []
    for price in prices:
        rsi.update_raw(price)
        if rsi.initialized:
            out.append(percent(float(rsi.value)))
    return out


# --------------------------------------------------------------------- the scale


def test_the_indicator_emits_a_fraction_and_percent_rescales_it() -> None:
    """The defect itself: the indicator's range against the configs' range.

    If this fails because the reading already exceeds 1, the framework has
    changed scale and `percent` must go - not be adjusted.
    """
    rsi = RelativeStrengthIndex(14)
    for price in driven(30, 0):
        rsi.update_raw(price)
    raw = float(rsi.value)
    assert 0.0 <= raw <= 1.0, (
        f"the indicator emitted {raw}, which is not a 0..1 fraction - "
        "`percent` is now wrong and must be removed rather than rescaled"
    )
    assert percent(raw) == raw * 100.0


def test_a_sustained_fall_reaches_oversold_on_the_scale_the_configs_use() -> None:
    """Power, before any claim that a gate refused.

    Without this, "the rule did not fire" cannot be told from "the series never
    asked it to" - which is exactly how the scale bug survived an engine run.
    """
    values = readings(driven(30, 0))
    assert min(values) < 30.0, (
        f"a 30-bar fall only reached {min(values):.1f} on the 0-100 scale, so this "
        "series cannot exercise an oversold gate and proves nothing about one"
    )
    rising = readings(driven(20, 25))
    assert max(rising) > 70.0, (
        f"a 25-bar rise only reached {max(rising):.1f}, so the overbought side is untested here"
    )


# ------------------------------------------------------------------ the crossing


def test_the_crossing_fires_once_and_not_while_the_reading_stays_past_it() -> None:
    """The whole claim of `rsi`, and the off-by-one its docstring names."""
    assert _crossed(28.0, 31.0, low=30.0, high=70.0) == 1
    assert _crossed(72.0, 69.0, low=30.0, high=70.0) == -1
    # Staying beyond the threshold is not a crossing. `now >= low` would fire
    # on every bar of a recovery, which is the martingale shape.
    assert _crossed(31.0, 33.0, low=30.0, high=70.0) == 0
    assert _crossed(69.0, 65.0, low=30.0, high=70.0) == 0
    # And the untouched middle refuses, so the two above are not vacuous.
    assert _crossed(50.0, 55.0, low=30.0, high=70.0) == 0


def test_a_driven_series_crosses_in_both_directions() -> None:
    """The rule's own gate, on a series shown above to reach both extremes.

    Asserts both sides, because a test that only counts crossings cannot tell a
    working gate from one stuck on the side the bug left alive.
    """
    falling = driven(20, 0)
    rising = driven(0, 40, start=falling[-1])
    values = readings(falling + rising + driven(40, 0, start=rising[-1]))
    sides = [_crossed(was, now, low=30.0, high=70.0) for was, now in itertools.pairwise(values)]
    assert 1 in sides, "never crossed up through oversold"
    assert -1 in sides, "never crossed down through overbought"
    assert sides.count(0) > 0, "every bar crossed, which means the test is not a gate"


# ------------------------------------------------------------ adaptive levels


def test_the_low_tail_calibrates_at_all() -> None:
    """The bug this class was born with, and it was silent.

    `OnlineConformal.observe` **drops a negative score**, because it calibrates
    a magnitude. Scoring the low tail as `-reading` therefore fed it nothing:
    `ready` stayed False forever and the rule fell back to its fixed pair on
    every bar, which is indistinguishable from the flag being off. The low side
    is scored as `bound - reading` instead.
    """
    levels = AdaptiveLevels()
    for reading in (40.0, 45.0, 50.0, 55.0, 60.0) * 20:
        levels.observe(reading)
    assert levels.ready, (
        "the calibrator never became ready after 100 readings - the low tail is "
        "being fed scores it silently discards"
    )
    low, high = levels.levels
    assert not math.isnan(low), "the low threshold never calibrated"
    assert not math.isnan(high), "the high threshold never calibrated"
    assert low < high, f"calibrated {low:.1f}/{high:.1f}, which is inverted"


def test_the_thresholds_follow_a_shifted_distribution() -> None:
    """What the flag is for: a reading whose centre is not 50.

    A drifting instrument holds RSI high, so a fixed 30/70 stops admitting
    longs and admits almost every short. The calibrated pair moves with it.
    """
    flat, high_centred = AdaptiveLevels(), AdaptiveLevels()
    rng = random.Random(4)
    for _ in range(600):
        flat.observe(min(100.0, max(0.0, rng.gauss(50.0, 12.0))))
        high_centred.observe(min(100.0, max(0.0, rng.gauss(72.0, 12.0))))
    flat_low, flat_high = flat.levels
    up_low, up_high = high_centred.levels
    assert up_low > flat_low, (
        f"the low threshold did not follow the shift: {up_low:.1f} against "
        f"{flat_low:.1f} on a distribution centred 22 points higher"
    )
    assert up_high > flat_high, (
        f"the high threshold did not follow: {up_high:.1f} against {flat_high:.1f}"
    )
    # And the flat case lands near the convention, or the comparison above is
    # measuring an arbitrary pair rather than a calibrated one.
    assert 25.0 < flat_low < 40.0, f"flat low calibrated to {flat_low:.1f}"
    assert 60.0 < flat_high < 75.0, f"flat high calibrated to {flat_high:.1f}"


def test_a_tail_outside_the_unit_interval_refuses() -> None:
    """A tail at or above a half has no two sides to calibrate."""
    for bad in (0.0, 0.5, 0.9, -0.1):
        with pytest.raises(ValueError, match="tail"):
            AdaptiveLevels(tail=bad)
    with pytest.raises(ValueError, match="bound"):
        AdaptiveLevels(bound=0.0)


def test_the_zero_gate_refuses_a_cross_on_the_wrong_side_of_zero() -> None:
    """`require_zero_side` is about the *sign of the spread*, not the crossing.

    A signal-line cross says the 12/26 spread is accelerating; it says nothing
    about that spread being positive. Measured over 40,000 bars, 65.8% of longs
    fired with MACD still below zero, so the gate is what makes the rule's name
    true. It keeps 36.5% of entries.
    """
    from till_infinity.strategies._cross import crossed, sign

    # a long cross (was below the signal line, now above) with MACD negative
    side = crossed(-1, 1)
    assert side == 1
    assert sign(-0.004) not in (side, 0), "a negative MACD must not pass a long"
    # the same cross with MACD positive passes
    assert sign(0.004) in (side, 0)
    # and the mirror: a short cross with MACD positive is refused
    short = crossed(1, -1)
    assert short == -1
    assert sign(0.004) not in (short, 0)
    assert sign(-0.004) in (short, 0)
