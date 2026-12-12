"""The activity floors: either one admits a bar.

The volatility leg reads the bar's true range rather than a smoothed average,
because a 14-period ATR's ratio-to-median has sd 0.146 against raw true range's
0.593, so one ratio meant two strictnesses. What the volume leg reads depends on
the venue - traded size on a crypto exchange, a quote count on MT5.
"""

import pytest

from till_infinity.strategies._activity import Activity


def bar(gate: Activity, *, tr: float = 1.0, volume: float = 100.0) -> None:
    """Feed one bar whose true range is `tr`, with no gap to the previous close."""
    gate.observe(high=100.0 + tr, low=100.0, close=100.0, volume=volume)


def warmed(gate: Activity, *, tr: float = 1.0, volume: float = 100.0) -> Activity:
    # span + 1, because the newest bar is excluded from its own median.
    for _ in range(gate.span + 1):
        bar(gate, tr=tr, volume=volume)
    return gate


def test_both_floors_off_admits_everything() -> None:
    """The default must change no rule's behaviour."""
    gate = Activity()
    assert not gate.on
    bar(gate, tr=0.0, volume=0.0)
    assert gate.admits()
    warmed(gate)
    bar(gate, tr=1e-9, volume=0.0)
    assert gate.admits(), "warm, both legs off, a dead bar: still admitted"


def test_a_warming_filter_refuses_nothing() -> None:
    """Until the window holds span + 1 bars there is no median to judge against."""
    gate = Activity(vol_ratio=5.0, span=50)
    bar(gate, tr=0.001, volume=0.0)
    assert gate.admits(), "no median yet: admit"
    # one short of ready: span bars in the window, span + 1 needed
    for _ in range(gate.span - 2):
        bar(gate, tr=1.0, volume=100.0)
    bar(gate, tr=0.001, volume=0.0)
    assert len(gate._range) == gate.span, "the window is one short of ready"
    assert gate.admits(), "one bar short: still admit"
    # the next bar makes it ready, and now a dead bar is refused
    bar(gate, tr=0.001, volume=0.0)
    assert not gate.admits(), "ready, and 0.001 is far below 5x the median"


def test_the_volatility_floor_is_a_multiple_of_its_own_median() -> None:
    gate = warmed(Activity(vol_ratio=2.0, span=20), tr=1.0)
    bar(gate, tr=1.9, volume=0.0)
    assert not gate.admits()
    bar(gate, tr=2.0, volume=0.0)
    assert gate.admits()
    bar(gate, tr=50.0, volume=0.0)
    assert gate.admits()


def test_the_volume_floor_works_the_same_way() -> None:
    gate = warmed(Activity(volume_ratio=1.5, span=20), volume=100.0)
    bar(gate, tr=0.0, volume=149.0)
    assert not gate.admits()
    bar(gate, tr=0.0, volume=150.0)
    assert gate.admits()


def test_either_floor_admits_when_both_are_on() -> None:
    """The operator's rule: trade when at least one is present."""
    gate = warmed(Activity(vol_ratio=2.0, volume_ratio=1.5, span=20), tr=1.0, volume=100.0)
    bar(gate, tr=3.0, volume=10.0)
    assert gate.admits(), "volatility alone is enough"
    bar(gate, tr=0.1, volume=400.0)
    assert gate.admits(), "volume alone is enough"
    bar(gate, tr=3.0, volume=400.0)
    assert gate.admits(), "both is enough"
    bar(gate, tr=0.1, volume=10.0)
    assert not gate.admits(), "neither admits nothing"


def test_one_leg_warm_and_one_cold_uses_only_the_warm_leg() -> None:
    """A leg that cannot answer must not veto, nor count as a pass."""
    gate = Activity(vol_ratio=2.0, volume_ratio=1.5, span=10)
    for _ in range(11):
        bar(gate, tr=1.0, volume=float("nan"))
    bar(gate, tr=3.0, volume=0.0)
    assert gate.admits(), "the warm volatility leg clears"
    bar(gate, tr=0.5, volume=999.0)
    assert not gate.admits(), "the volume leg never warmed, so a big volume cannot admit"


def test_a_zero_median_cannot_admit_or_refuse() -> None:
    """A dead instrument gives a zero median; dividing by it is not a decision."""
    gate = warmed(Activity(volume_ratio=1.5, span=10), tr=1.0, volume=0.0)
    bar(gate, tr=0.0, volume=0.0)
    assert gate.admits()


def test_reset_drops_both_windows() -> None:
    gate = warmed(Activity(vol_ratio=2.0, span=10), tr=1.0)
    bar(gate, tr=1.0, volume=0.0)
    assert not gate.admits()
    gate.reset()
    bar(gate, tr=1.0, volume=0.0)
    assert gate.admits(), "after a reset it is warming again"


def test_a_bad_span_or_negative_floor_is_refused() -> None:
    with pytest.raises(ValueError, match="needs two bars"):
        Activity(span=1)
    with pytest.raises(ValueError, match="cannot be negative"):
        Activity(vol_ratio=-0.1)
    with pytest.raises(ValueError, match="cannot be negative"):
        Activity(volume_ratio=-0.1)


def test_a_nan_reading_is_dropped_not_recorded_as_zero() -> None:
    gate = Activity(vol_ratio=2.0, span=5)
    for _ in range(6):
        bar(gate, tr=float("nan"), volume=10.0)
    bar(gate, tr=0.001, volume=0.0)
    assert gate.admits(), "nothing valid recorded: admit"
