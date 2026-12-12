"""The activity floors: either one admits a bar.

What the volume leg reads depends on the venue - traded size on a crypto
exchange, a quote count on MT5, where `real_volume` is zero and there is no
depth. These tests pin the OR, the off-by-default, and the warming behaviour.
"""

import pytest

from till_infinity.strategies._activity import Activity


def warmed(gate: Activity, *, vol: float = 1.0, volume: float = 100.0) -> Activity:
    # span + 1, because the newest bar is excluded from its own median.
    for _ in range(gate.span + 1):
        gate.observe(vol=vol, volume=volume)
    return gate


def test_both_floors_off_admits_everything() -> None:
    """The default must change no rule's behaviour."""
    gate = Activity()
    assert not gate.on
    assert gate.admits(vol=0.0, volume=0.0)
    assert warmed(gate).admits(vol=1e-9, volume=0.0)


def test_a_warming_filter_refuses_nothing() -> None:
    gate = Activity(vol_ratio=5.0, span=50)
    assert gate.admits(vol=0.001, volume=0.0), "no median yet: admit"
    for _ in range(49):
        gate.observe(vol=1.0, volume=100.0)
    assert gate.admits(vol=0.001, volume=0.0), "one bar short: still admit"


def test_the_volatility_floor_is_a_multiple_of_its_own_median() -> None:
    gate = warmed(Activity(vol_ratio=2.0, span=20), vol=1.0)
    assert not gate.admits(vol=1.9, volume=0.0)
    assert gate.admits(vol=2.0, volume=0.0)
    assert gate.admits(vol=50.0, volume=0.0)


def test_the_volume_floor_works_the_same_way() -> None:
    gate = warmed(Activity(volume_ratio=1.5, span=20), volume=100.0)
    assert not gate.admits(vol=0.0, volume=149.0)
    assert gate.admits(vol=0.0, volume=150.0)


def test_either_floor_admits_when_both_are_on() -> None:
    """The operator's rule: trade when at least one is present."""
    gate = warmed(Activity(vol_ratio=2.0, volume_ratio=1.5, span=20), vol=1.0, volume=100.0)
    assert gate.admits(vol=3.0, volume=10.0), "volatility alone is enough"
    assert gate.admits(vol=0.1, volume=400.0), "volume alone is enough"
    assert gate.admits(vol=3.0, volume=400.0), "both is enough"
    assert not gate.admits(vol=0.1, volume=10.0), "neither admits nothing"


def test_one_leg_warm_and_one_cold_uses_only_the_warm_leg() -> None:
    """A leg that cannot answer must not veto, nor count as a pass."""
    gate = Activity(vol_ratio=2.0, volume_ratio=1.5, span=10)
    for _ in range(11):
        gate.observe(vol=1.0, volume=float("nan"))
    assert gate.admits(vol=3.0, volume=0.0), "the warm volatility leg clears"
    assert not gate.admits(vol=0.5, volume=999.0), (
        "the volume leg never warmed, so a big volume cannot admit"
    )


def test_a_zero_median_cannot_admit_or_refuse() -> None:
    """A dead instrument gives a zero median; dividing by it is not a decision."""
    gate = warmed(Activity(volume_ratio=1.5, span=10), vol=1.0, volume=0.0)
    assert gate.admits(vol=0.0, volume=0.0)


def test_reset_drops_both_windows() -> None:
    gate = warmed(Activity(vol_ratio=2.0, span=10), vol=1.0)
    assert not gate.admits(vol=1.0, volume=0.0)
    gate.reset()
    assert gate.admits(vol=1.0, volume=0.0), "after a reset it is warming again"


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
        gate.observe(vol=float("nan"), volume=10.0)
    assert gate.admits(vol=0.001, volume=0.0), "nothing valid recorded: admit"
