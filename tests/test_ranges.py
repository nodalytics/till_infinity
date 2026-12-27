"""`facts.ranges.RangeState`: the box, the break, and the scale of efficiency and drift.

The market makers publish this reading on every quote and the study that scored it imported
the same class, so a change here changes what both of them mean.
"""

from __future__ import annotations

import math
import random

import pytest

from till_infinity.facts.ranges import RangeState


def feed(state: RangeState, closes: list[float], half: float = 0.0) -> list:
    out = []
    for c in closes:
        state.update(c + half, c - half, c)
        out.append(state.reading)
    return out


def oscillation(n: int, price: float = 2.35, amp: float = 0.02) -> list[float]:
    return [price + amp * math.sin(i * 2 * math.pi / 24) for i in range(n)]


def test_a_two_sided_market_reads_inside_its_box():
    """The control: a gate on `inside` must let a range through, or it refuses everything."""
    readings = feed(RangeState(reach=5, window=30), oscillation(400), half=0.002)
    late = readings[100:]
    assert sum(r.inside for r in late) / len(late) > 0.6
    boxed = [r for r in late if r.inside]
    assert all(r.low < r.high for r in boxed)


def test_a_close_beyond_the_box_is_a_break_on_that_side_and_leaves_it():
    """Without this the gate would keep quoting into a trend that has already left the range."""
    state = RangeState(reach=5, window=30)
    feed(state, oscillation(200), half=0.002)
    up = feed(state, [2.40 + 0.004 * i for i in range(10)], half=0.001)
    assert up[-1].broke == 1
    assert not up[-1].inside
    down = RangeState(reach=5, window=30)
    feed(down, oscillation(200), half=0.002)
    assert feed(down, [2.30 - 0.004 * i for i in range(10)], half=0.001)[-1].broke == -1


def test_a_new_box_clears_the_break():
    """A break that never cleared would read as a trend for ever after one breakout."""
    state = RangeState(reach=5, window=30)
    feed(state, oscillation(200), half=0.002)
    feed(state, [2.40 + 0.004 * i for i in range(10)], half=0.001)
    after = feed(state, oscillation(300, price=2.45), half=0.002)
    assert after[-1].broke == 0
    assert any(r.inside for r in after[-50:])


def test_efficiency_is_a_fraction_and_drift_a_log_return_per_bar():
    """Scale contract: efficiency 0..1, drift a fraction of price per bar - not bp, not percent."""
    line = feed(RangeState(window=30), [50_000.0 * math.exp(1e-4 * i) for i in range(60)])[-1]
    assert line.efficiency == pytest.approx(1.0)
    assert line.drift == pytest.approx(1e-4, rel=1e-6)
    assert line.drift_se == pytest.approx(0.0, abs=1e-12)
    zigzag = feed(RangeState(window=30), [50_000.0 * (1 + 1e-3 * (i % 2)) for i in range(60)])[-1]
    assert zigzag.efficiency < 0.05
    rng = random.Random(3)
    walk, p = [], 0.61
    for _ in range(3000):
        p *= math.exp(rng.gauss(0, 1e-3))
        walk.append(p)
    eff = [r.efficiency for r in feed(RangeState(window=30), walk) if r.efficiency is not None]
    assert min(eff) >= 0.0
    assert max(eff) <= 1.0
    assert 0.08 < sum(eff) / len(eff) < 0.25  # E|Z| / (sqrt(30) E|z|) = 0.18 on a walk


def test_an_unwarmed_reading_omits_its_columns_rather_than_writing_zeros():
    """A zero written before warm-up reads later as a measured flat drift."""
    state = RangeState(reach=5, window=30)
    feed(state, oscillation(5))
    cols = state.reading.features()
    assert not {"drift_bp", "range_efficiency", "range_low"} & set(cols)
    feed(state, oscillation(100))
    assert {"drift_bp", "drift_se_bp", "range_efficiency"} <= set(state.reading.features())
