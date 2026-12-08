"""Giving a pinned lever its room back, and refusing to claim it is verified.

Production reported eight feed-intervals with a pinned member for five days,
and #468 named the ends: **7 at the ceiling with an `excess` of 1.08 to 1.93
and 3 at the floor at 0.41**, all on 15m FX majors. Both defects at once, on
different members of the same pools.

**The clamp is a multiple of the member's own base**, so both ends are one
disease: the base is mis-scaled for that feed, and a `+/- 1000x` window centred
on the wrong value runs out at one end. Widening the window is the wrong fix -
`adapting-strata.md` measured a released lever wanting 1.3 to 4.2 **million**,
and a loop with that much authority in one window chases noise - so instead the
lever re-bases: the achieved factor folds into the base and the factor resets,
which leaves the output identical and the authority restored.

**What these tests do and do not establish.** They pin the mechanism's
invariants: when it fires, that it does not move the lever, that it is bounded,
and that every guard holds. They do **not** show it repairs a real pinned
lever, and `TestWhyThisIsNotValidatedHere` is the reason - driven through this
member a *correctly* based lever also sits on its ceiling at `excess` 6.2, so a
synthetic walk cannot tell a repaired loop from a broken one. That is why the
mechanism ships disabled.
"""

from __future__ import annotations

import math

import numpy as np

from till_infinity.statespace.dynamics.adapting import (
    PATIENCE,
    REBASES,
    Adapting,
)
from till_infinity.statespace.filters.family import members


def _wrapped(*, scale: float, allowed: int = REBASES, mode: str = "matching") -> Adapting:
    """A `kalman` member whose lever starts mis-scaled by `scale`."""

    def build():
        got = members()["kalman"]()
        got.jerk = float(got.jerk) * scale
        return got

    one = Adapting(build=build, lever="jerk", mode=mode)
    one.rebases_allowed = allowed
    return one


def _drive(one: Adapting, *, steps: int, sd: float = 0.004, seed: int = 7) -> None:
    rng = np.random.default_rng(seed)
    level = 0.0
    for i in range(steps):
        level += float(rng.standard_normal()) * sd
        one.update(level, sd * sd, when=float(i))


def _lever(one: Adapting) -> float:
    return float(getattr(one._member, one.lever))


class TestItIsOffUnlessAskedFor:
    """**The default is zero**, because the mechanism is unverified and the
    published spread now sets stop distances through `projecting.plan`.
    """

    def test_a_plain_lever_never_rebases_however_pinned_it_gets(self):
        one = _wrapped(scale=1e-4, allowed=0)
        _drive(one, steps=1200)
        assert one.clamped, "the fixture has to pin, or it tests nothing"
        assert one.rebases == 0
        assert math.isclose(one.rebased, 1.0)

    def test_the_shipped_default_is_zero(self):
        def build():
            return members()["kalman"]()

        assert Adapting(build=build, lever="jerk").rebases_allowed == 0


class TestTheMechanismWhenEnabled:
    def test_it_fires_on_a_lever_that_has_run_out_of_room(self):
        one = _wrapped(scale=1e-4)
        _drive(one, steps=1200)
        assert one.rebases > 0, (one.factor, one.excess)
        #: `rebased` is the authority `factor` alone stops reporting.
        assert one.rebased > 1.0

    def test_the_lever_does_not_jump_when_it_rebases(self):
        """**Continuous at the instant of the re-base.** Folding the factor into
        the base and resetting leaves `base * factor` identical, so the member's
        next prediction is the one it would have made anyway. This is the same
        filter with its room back, not a different one.
        """
        one = _wrapped(scale=1e-4)
        rng = np.random.default_rng(7)
        level, sd = 0.0, 0.004
        seen = 0
        for i in range(1200):
            was, before = one.rebases, _lever(one)
            level += float(rng.standard_normal()) * sd
            one.update(level, sd * sd, when=float(i))
            if one.rebases != was:
                seen += 1
                after = _lever(one)
                #: The same update also takes its own step, so the bound is
                #: that step - what is excluded is the 1000x discontinuity a
                #: naive reset to 1.0 would produce.
                assert 0.5 < after / before < 2.0, (i, before, after)
        assert seen > 0, "the fixture has to re-base at least once"

    def test_it_is_bounded(self):
        one = _wrapped(scale=1e-30)
        _drive(one, steps=3000)
        assert one.rebases <= REBASES, one.rebases

    def test_a_transient_pin_does_not_rebase(self):
        """A lever touches a stop whenever a burst arrives, and the base is
        where a burst cannot be taken back out.
        """
        one = _wrapped(scale=1.0)
        one.factor = one.most
        one.excess = 1.4
        for i in range(PATIENCE - 1):
            one.update(0.001 * i, 1e-6, when=float(i))
        assert one.rebases == 0

    def test_an_honest_loop_never_rebases(self):
        """`honest` is the result the loop exists for. Pinned and honest is a
        lever that is right, and moving it would break that.
        """
        one = _wrapped(scale=1.0)
        one.steps = int(one.memory) + 1
        one.factor = one.most
        one.excess = 1.0
        assert one.honest, "the fixture has to be honest, or it tests nothing"
        for i in range(PATIENCE * 3):
            one.update(0.0, 1e-6, when=float(i))
        assert one.rebases == 0

    def test_the_null_arm_never_rebases(self):
        """`mode="none"` is the comparison arm and must not adapt at all."""
        one = _wrapped(scale=1e-4, mode="none")
        _drive(one, steps=1200)
        assert one.rebases == 0
        assert one.factor == 1.0


class TestWhyThisIsNotValidatedHere:
    """**The baseline, which is why no repair is claimed.**

    `reproduce-the-baseline-before-an-increment`. A first version of these
    tests asserted that a re-based lever reaches `honest`, and the readings
    looked like it worked: `excess` fell from 150 to 21 once re-basing was
    allowed. Then the baseline was run, and a *correctly* based lever in the
    same harness also pinned at its ceiling and was never honest.

    So the harness cannot distinguish a repaired loop from a broken one, and
    every convergence number it produced was worthless. This test exists so
    the next person does not spend the morning the same way.
    """

    def test_a_correctly_based_lever_also_pins_here(self):
        one = _wrapped(scale=1.0, allowed=0)
        _drive(one, steps=3000)
        assert one.clamped, "if this ever stops pinning, the harness got better"
        assert not one.honest, one.excess
        #: Driven by a pure walk this member's spread is several times too
        #: small whatever its lever does, which is a model mismatch rather
        #: than a saturated lever - and no amount of `Q` repairs one.
        assert one.excess > 2.0, one.excess
