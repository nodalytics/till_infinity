"""A price-basis readout, so `plan` can be pointed at a production readout.

`projecting.plan` has had **no consumers** since it was written on 2026-10-17,
and the reason is a unit gap rather than neglect. `project` draws its steps
from `readout.covering`, so it needs a readout whose tracked quantity *is* the
basis being projected. This service folds **log variance** - `volatility_bps`
says `exp(value / 2)` is a return standard deviation - so pointing `project` at
a production readout would project variance and label the result a price.

`basis_scale` does not bridge it: its own docstring says it rescales between
price bases such as `close` and `ohlc3`, and that it is "**not** inferred,
because inferring it from the same bars that produced the residuals is how a
scale error gets laundered into a result".

So the bridge is explicit, and these tests pin the two properties that make it
safe: the band is the **t** band the package already measured, not a Gaussian
one, and the stop it leads to does not depend on the price scale.
"""

from __future__ import annotations

import math
from typing import ClassVar

from till_infinity.statespace.dynamics.tails import dof_for, reach
from till_infinity.statespace.projecting import plan, priced, project


def _variance_readout(*, sigma: float, interval: str = "15m"):
    """A readout that tracks log variance, as the service's own does."""
    from till_infinity.statespace.facade import Readout

    return Readout(
        feed="eurusd",
        interval=interval,
        at=0.0,
        value=2.0 * math.log(sigma),
        spread=1e-8,
    )


class TestThePriceBasisReadout:
    def test_the_level_is_the_entry_and_the_step_is_the_return_sd(self):
        got = priced(_variance_readout(sigma=0.0004), entry=1.0850)
        assert math.isclose(math.exp(got.value), 1.0850, rel_tol=1e-9)
        #: `spread` is a variance, which is what every member here takes.
        assert math.isclose(math.sqrt(got.spread), 0.0004, rel_tol=1e-6)

    def test_the_band_is_the_t_band_the_package_measured(self):
        """Not a Gaussian one. At 15m the dof is 4.0 and the gap is the point."""
        sigma = 0.0004
        got = priced(_variance_readout(sigma=sigma), entry=1.0850)
        band = got.covering(0.95)
        assert band is not None
        half = (band.high - band.low) / 2.0
        assert math.isclose(half / sigma, reach(0.95, dof_for("15m")), rel_tol=0.02)

    def test_it_is_wider_than_a_gaussian_where_that_matters(self):
        """`band-coverage.md` measured a 0.999 Gaussian band breached 14.80x."""
        sigma = 0.0004
        got = priced(_variance_readout(sigma=sigma), entry=1.0850)
        band = got.covering(0.99)
        half = (band.high - band.low) / 2.0
        #: 2.576 is the Gaussian multiplier at 0.99.
        assert half / sigma > 2.576

    def test_the_interval_decides_the_dof_and_a_longer_bar_is_thinner_tailed(self):
        """`DOF` runs 4.0 at 15m to 5.0 at 1d, so the 1d band is tighter."""
        sigma = 0.0004
        fast = priced(_variance_readout(sigma=sigma, interval="15m"), entry=1.0)
        slow = priced(_variance_readout(sigma=sigma, interval="1d"), entry=1.0)
        at = 0.995
        assert (fast.covering(at).high - fast.covering(at).low) > (
            slow.covering(at).high - slow.covering(at).low
        )


class TestTheStopDoesNotDependOnThePriceScale:
    """**The test a synthetic at 1.0 cannot run.**

    `a-synthetic-at-price-one-hides-scale-bugs` records that a relative-sd bug
    and a price-offset bug coincide at a price of 1.0. The planned stop is
    expressed in volatility units, so the entry has to cancel out of it: a
    stop of 2.3 volatility units on EURUSD at 1.085 must still read 2.3 on
    gold at 2000.
    """

    @staticmethod
    def _stop_in_vol_units(entry: float) -> float:
        sigma = 0.0004
        got = priced(_variance_readout(sigma=sigma), entry=entry)
        proj = project(got, ahead=40, paths=1500, seed=5)
        made = plan(proj, side=1, breach=0.60, cost=0.02)
        assert made is not None, "the fixture must produce a deliverable plan"
        #: `risk` is a log-price distance here, so one volatility unit is
        #: `sigma` and the entry cancels - which is the invariant.
        return made.risk / sigma

    def test_fx_and_gold_agree_to_the_path_noise(self):
        fx = self._stop_in_vol_units(1.0850)
        gold = self._stop_in_vol_units(2000.0)
        assert math.isclose(fx, gold, rel_tol=1e-6), (fx, gold)

    def test_and_it_is_not_accidentally_one(self):
        """A stop of exactly 1.0 vol unit would mean the geometry is inert."""
        assert self._stop_in_vol_units(1.0850) > 1.0


class TestTheProposalCarriesTheSolvedGeometry:
    """`proposal_for` sets the stop from the paths, and says what it replaced.

    The point of the exercise: the shipped stop was an ATR multiple chosen by
    hand, and an ATR multiple carries no coverage guarantee. These pin that the
    solved number actually reaches the payload, because `projecting.plan` sat
    unused for seven weeks and a wiring that quietly never fires is the same
    defect again.
    """

    @staticmethod
    def _readout(sigma: float = 0.0004, surprise: float = 3.5):
        from till_infinity.statespace.facade import Readout

        return Readout(
            feed="eurusd",
            interval="15m",
            at=0.0,
            value=2.0 * math.log(sigma),
            spread=1e-8,
            surprise=surprise,
        )

    #: Open below close, so `direction_of` takes the long side.
    BAR: ClassVar[dict[str, float]] = {
        "open": 1.0840,
        "close": 1.0850,
        "high": 1.0855,
        "low": 1.0838,
    }

    def test_the_stop_is_solved_and_the_shipped_one_is_kept_beside_it(self):
        from till_infinity.statespace.proposing import proposal_for

        got = proposal_for(self._readout(), self.BAR, trigger=3.0, stop_vol=2.0)
        assert got is not None, "a 3.5 surprise above a 3.0 trigger must propose"
        features = got["features"]
        assert "plan_stopped" in features, "the planner never fired"
        assert features["shipped_stop_vol"] == 2.0
        assert features["stop_vol"] != features["shipped_stop_vol"], features
        #: Solved for a 0.60 breach, so most paths reach it - which is the
        #: measured truth about this desk's stops, not a loosening of them.
        assert 0.55 <= features["plan_stopped"] <= 0.65, features["plan_stopped"]
        assert features["plan_breach"] == 0.60

    def test_the_planner_can_be_turned_off_and_then_nothing_moves(self):
        from till_infinity.statespace.proposing import proposal_for

        got = proposal_for(self._readout(), self.BAR, trigger=3.0, stop_vol=2.0, plan_prices=False)
        features = got["features"]
        assert features["stop_vol"] == features["shipped_stop_vol"] == 2.0
        assert "plan_stopped" not in features

    def test_a_neutral_bar_proposes_nothing_so_there_is_nothing_to_plan(self):
        from till_infinity.statespace.proposing import proposal_for

        doji = {"open": 1.0850, "close": 1.0850, "high": 1.086, "low": 1.084}
        assert proposal_for(self._readout(), doji, trigger=3.0) is None

    def test_the_edge_it_reports_is_the_requirement_not_a_promise(self):
        """`plan_edge` is what the geometry needs, and the desk has about zero.

        `direction-is-closed-not-just-null` measured a gate that correctly
        finds a planted drift at z +2.90 earning 2% of a spread. A positive
        requirement here is therefore a refusal in disguise, and reporting it
        is the whole value of the number.
        """
        from till_infinity.statespace.proposing import proposal_for

        got = proposal_for(self._readout(), self.BAR, trigger=3.0)
        assert got["features"]["plan_edge"] > 0.0
