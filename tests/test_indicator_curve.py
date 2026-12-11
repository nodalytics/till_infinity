"""The slope, when the trend is not a straight line.

`fit` answers "which way, and how convincingly" with a line, and a line cannot
say whether that slope is growing or decaying. These pin the generalisation:
that degree 1 *is* the old line and not a second opinion about it, that a
planted curve comes back exactly, and that both readings are scale-free - the
property `a synthetic at price 1.0 hides scale bugs` is about, so the curve is
measured at gold scale as well as at FX scale.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from till_infinity.indicators.bars import Scale
from till_infinity.indicators.candles import Bar as Ohlc
from till_infinity.indicators.trend import (
    ATR_SPAN,
    MOST_DEGREE,
    NAN,
    Slope,
    atr,
    bend_vol,
    curve,
    fit,
    slope_vol,
)


def _bars(closes) -> list[Ohlc]:
    return [
        Ohlc(open=c, high=c * 1.001, low=c * 0.999, close=c, time=float(i))
        for i, c in enumerate(closes)
    ]


def _parabola(a: float, b: float, c: float, n: int) -> list[float]:
    return [a * i * i + b * i + c for i in range(n)]


class TestDegreeOneIsTheLine:
    """Not a second opinion about the line - the same number.

    Two fits of one window that disagree is exactly the drift this package was
    made a package to prevent, so this is pinned rather than assumed.
    """

    def test_the_slope_matches_the_channel(self):
        closes = [1.0 + 0.003 * i + 0.0007 * math.sin(i / 3) for i in range(60)]
        line = fit(_bars(closes), span=60)
        got = curve(_bars(closes), span=60, degree=1)
        assert got is not None
        assert line is not None
        assert math.isclose(got.slope, line.slope, rel_tol=1e-12)

    def test_the_fit_quality_matches_too(self):
        closes = [1.0 + 0.003 * i + 0.0007 * math.sin(i / 3) for i in range(60)]
        line = fit(_bars(closes), span=60)
        got = curve(_bars(closes), span=60, degree=1)
        assert line is not None
        assert got is not None
        assert math.isclose(got.r2, line.r2, rel_tol=1e-12)
        assert math.isclose(got.stderr, line.stderr, rel_tol=1e-12)

    def test_a_line_cannot_bend(self):
        """Zero, and a true statement rather than a missing value."""
        got = curve(_bars([1.0 + 0.002 * i for i in range(40)]), span=40, degree=1)
        assert got is not None
        assert got.bend == 0.0

    def test_a_line_has_no_turning_point(self):
        got = curve(_bars([1.0 + 0.002 * i for i in range(40)]), span=40, degree=1)
        assert got is not None
        assert got.turning is None


class TestAPlantedCurveComesBack:
    """The arithmetic, against a shape whose derivatives are known exactly."""

    def test_the_bend_is_twice_the_quadratic_term(self):
        got = curve(_bars(_parabola(2e-5, -1.5e-3, 1.2, 80)), span=80, degree=2)
        assert got is not None
        assert math.isclose(got.bend, 2 * 2e-5, rel_tol=1e-9)

    def test_the_slope_is_the_derivative_at_the_last_bar(self):
        got = curve(_bars(_parabola(2e-5, -1.5e-3, 1.2, 80)), span=80, degree=2)
        assert got is not None
        assert math.isclose(got.slope, 2 * 2e-5 * 79 + -1.5e-3, rel_tol=1e-9)

    def test_it_finds_the_vertex(self):
        """**What the curve buys over the line.** The slope flips sign at 37.5
        bars into this window, and a line fitted to the same closes reports one
        slope for the whole of it.
        """
        got = curve(_bars(_parabola(2e-5, -1.5e-3, 1.2, 80)), span=80, degree=2)
        assert got is not None
        assert got.turning is not None
        assert math.isclose(got.turning, 1.5e-3 / (2 * 2e-5), rel_tol=1e-9)

    def test_a_curve_through_a_curve_explains_all_of_it(self):
        got = curve(_bars(_parabola(2e-5, -1.5e-3, 1.2, 80)), span=80, degree=2)
        assert got is not None
        assert math.isclose(got.r2, 1.0, abs_tol=1e-12)

    @pytest.mark.parametrize("degree", [2, 3])
    def test_it_agrees_with_numpy(self, degree: int):
        rng = np.random.default_rng(4)
        closes = list(1.1 + np.cumsum(rng.standard_normal(100)) * 1e-4)
        got = curve(_bars(closes), span=100, degree=degree)
        assert got is not None
        poly = np.polyfit(np.arange(100), np.array(closes), degree)
        assert math.isclose(got.slope, np.polyval(np.polyder(poly, 1), 99), rel_tol=1e-8)
        assert math.isclose(got.bend, np.polyval(np.polyder(poly, 2), 99), rel_tol=1e-8)


class TestTheReadingsAreScaleFree:
    """Gold at 2000 and EURUSD at 1.08 must read the same on one shape.

    A synthetic at price 1.0 hides this: there, a relative move and an absolute
    one are the same number.
    """

    def test_slope_and_bend_in_vol_units_do_not_move_with_price(self):
        def readings(scale: float) -> tuple[float, float]:
            closes = [scale * (1 + 2e-7 * i * i - 1e-4 * i) for i in range(60)]
            held = _bars(closes)
            shape = curve(held, span=60, degree=2)
            unit = atr(held, ATR_SPAN)
            return slope_vol(shape, unit), bend_vol(shape, unit)

        fx_slope, fx_bend = readings(1.0)
        gold_slope, gold_bend = readings(2000.0)
        assert math.isclose(fx_slope, gold_slope, rel_tol=1e-9)
        assert math.isclose(fx_bend, gold_bend, rel_tol=1e-9)

    def test_no_scale_reads_nan_rather_than_flat(self):
        """Zero would read as "straight", which is a claim nobody measured."""
        shape = curve(_bars(_parabola(2e-5, -1e-3, 1.2, 40)), span=40, degree=2)
        assert math.isnan(bend_vol(shape, 0.0))
        assert math.isnan(bend_vol(None, 1.0))


class TestWhatItRefusesToFit:
    def test_a_window_too_short_for_the_degree_is_none(self):
        """`degree + 2`: one fewer fits exactly, with no honest residual width."""
        closes = _parabola(1e-4, 1e-3, 1.0, 10)
        assert curve(_bars(closes), span=3, degree=2) is None
        assert curve(_bars(closes), span=4, degree=2) is not None

    def test_too_few_bars_is_none(self):
        assert curve(_bars(_parabola(1e-4, 1e-3, 1.0, 10)), span=40, degree=2) is None

    @pytest.mark.parametrize("degree", [0, -1, MOST_DEGREE + 1])
    def test_a_degree_it_will_not_take_is_none(self, degree: int):
        assert curve(_bars(_parabola(1e-4, 1e-3, 1.0, 60)), span=50, degree=degree) is None

    def test_a_flat_window_explains_nothing(self):
        """`fit`'s rule: a variance of zero is not a variance to explain."""
        got = curve(_bars([1.25] * 40), span=40, degree=2)
        assert got is not None
        assert got.r2 == 0.0

    def test_a_vertex_too_far_out_is_not_reported(self):
        """A near-straight window puts its vertex hundreds of bars away, and
        that is a number fitted to noise rather than a turn anyone can trade.
        """
        closes = [1.0 + 0.002 * i + 1e-12 * i * i for i in range(60)]
        got = curve(_bars(closes), span=60, degree=2)
        assert got is not None
        assert got.turning is None


class TestTheStreamingIndicator:
    def test_it_is_not_initialized_before_the_window_fills(self):
        one = Slope(span=30, degree=2)
        for close in _parabola(2e-5, -1e-3, 1.2, 20):
            one.handle_bar(_nautilus(close))
        assert not one.initialized
        assert math.isnan(one.value)

    def test_it_reads_the_planted_curve_once_full(self):
        one = Slope(span=40, degree=2, atr_span=14)
        closes = _parabola(2e-5, -1.5e-3, 1.2, 60)
        for close in closes:
            one.handle_bar(_nautilus(close))
        assert one.initialized
        held = _bars(closes)[-40:]
        want = curve(held, span=40, degree=2)
        assert want is not None
        assert math.isclose(one.bend * atr(_bars(closes), 14), want.bend, rel_tol=1e-9)

    def test_turning_is_relative_to_now_and_goes_negative_after_the_turn(self):
        """A trend that already rolled over reports a turn behind it."""
        one = Slope(span=40, degree=2)
        for close in _parabola(2e-5, -1.5e-3, 1.2, 70):
            one.handle_bar(_nautilus(close))
        assert one.turning is not None
        assert one.turning < 0.0

    def test_reset_forgets_everything(self):
        one = Slope(span=20, degree=2)
        for close in _parabola(2e-5, -1e-3, 1.2, 40):
            one.handle_bar(_nautilus(close))
        assert one.initialized
        one.reset()
        assert not one.initialized
        assert not one.has_inputs
        assert one.fitted is None
        assert math.isnan(one.value)

    @pytest.mark.parametrize(
        ("span", "degree"),
        [(3, 2), (4, 3), (10, MOST_DEGREE + 1), (10, 0)],
    )
    def test_it_refuses_a_shape_it_cannot_fit(self, span: int, degree: int):
        with pytest.raises(ValueError, match=r"degree|span"):
            Slope(span=span, degree=degree)


def _nautilus(close: float):
    """A minimal stand-in carrying what `Slope.handle_bar` reads."""

    class _Bar:
        def __init__(self, c: float) -> None:
            self.open = c
            self.high = c * 1.001
            self.low = c * 0.999
            self.close = c
            self.ts_event = 0

    return _Bar(close)


def test_nan_is_the_modules_own():
    assert math.isnan(NAN)


class TestTheProjection:
    """Continuing the curve off the end of its window."""

    def test_it_continues_a_planted_curve_exactly(self):
        got = curve(_bars(_parabola(2e-5, -1.5e-3, 1.2, 80)), span=80, degree=2)
        assert got is not None
        want = 2e-5 * 84**2 + -1.5e-3 * 84 + 1.2
        assert math.isclose(got.project(5), want, rel_tol=1e-9)

    def test_a_path_is_one_value_per_bar_ahead(self):
        got = curve(_bars(_parabola(2e-5, -1.5e-3, 1.2, 80)), span=80, degree=2)
        assert got is not None
        path = got.path(4)
        assert len(path) == 4
        assert math.isclose(path[0], got.project(1), rel_tol=1e-12)
        assert math.isclose(path[-1], got.project(4), rel_tol=1e-12)


class TestItLearnsWhatTheProjectionIsWorth:
    """**The control pair, and the whole point of the correction.**

    A polynomial continued off its window is arithmetic. Whether that
    arithmetic says anything about the next bar is a measurement, and this is
    the indicator measuring it on itself: `gain` is the least-squares slope of
    what happened on what was projected.
    """

    @staticmethod
    def _run(closes, **kw) -> Slope:
        one = Slope(span=40, degree=2, horizon=8, **kw)
        for close in closes:
            one.handle_bar(_nautilus(float(close)))
        return one

    def test_a_walk_teaches_it_the_projection_is_worthless(self):
        rng = np.random.default_rng(3)
        walk = 1.10 + np.cumsum(rng.standard_normal(4000)) * 2e-4
        one = self._run(walk)
        for ahead in (1, 8):
            got = one.gain(ahead)
            assert got is not None
            assert abs(got) < 0.1, (ahead, got)

    def test_a_trend_teaches_it_the_projection_is_worth_keeping(self):
        rng = np.random.default_rng(3)
        trend = 1.10 + np.arange(4000) * 2e-5 + np.cumsum(rng.standard_normal(4000)) * 2e-5
        one = self._run(trend)
        got = one.gain(8)
        assert got is not None
        assert got > 0.5, got

    def test_a_worthless_projection_collapses_to_flat(self):
        """Not to the raw extrapolation - to **here**, which is the honest
        answer when the window's shape says nothing about the next bar."""
        rng = np.random.default_rng(3)
        walk = 1.10 + np.cumsum(rng.standard_normal(4000)) * 2e-4
        one = self._run(walk)
        assert one.fitted is not None
        moved = abs(one.project(8) - one.fitted.last)
        raw = abs(one.project(8, corrected=False) - one.fitted.last)
        assert moved < 0.2 * raw, (moved, raw)

    def test_it_says_nothing_before_it_has_evidence(self):
        one = self._run(_parabola(2e-5, -1e-3, 1.2, 60))
        assert one.gain(8) is None
        assert one.skill(8) is None

    def test_without_evidence_the_projection_is_the_bare_curve(self):
        one = self._run(_parabola(2e-5, -1e-3, 1.2, 60))
        assert math.isclose(one.project(4), one.project(4, corrected=False), rel_tol=1e-12)

    def test_it_goes_on_learning_and_can_change_its_mind(self):
        """**`LOOKING` is what makes this never finish.** A gain earned on a
        trend has to decay once the trend stops, or the indicator would be
        reporting a regime that ended."""
        rng = np.random.default_rng(5)
        trend = 1.10 + np.arange(3000) * 3e-5 + np.cumsum(rng.standard_normal(3000)) * 2e-5
        one = self._run(trend)
        learned = one.gain(8)
        assert learned is not None
        assert learned > 0.5, learned
        walk = trend[-1] + np.cumsum(rng.standard_normal(6000)) * 2e-4
        for close in walk:
            one.handle_bar(_nautilus(float(close)))
        after = one.gain(8)
        assert after is not None
        assert after < learned - 0.3, (learned, after)

    def test_reset_forgets_what_it_learned(self):
        trend = 1.10 + np.arange(2000) * 2e-5
        one = self._run(trend)
        assert one.gain(8) is not None
        one.reset()
        assert one.gain(8) is None
        assert one.skill(8) is None


class TestTheLogAxis:
    """`ln(price)`, where a slope is a growth rate rather than a price step."""

    def test_the_same_shape_reads_the_same_at_any_price(self):
        """On the linear axis these differ by the price; on the log axis they
        are one number, which is what the axis is for."""

        def slope_at(scale: float) -> float:
            one = Slope(span=40, degree=2, axis=Scale.LOG)
            for i in range(60):
                one.handle_bar(_nautilus(scale * (1.0 + 3e-4) ** i))
            return one.fitted.slope if one.fitted else float("nan")

        assert math.isclose(slope_at(1.08), slope_at(2000.0), rel_tol=1e-9)

    def test_a_constant_growth_rate_reads_as_that_rate(self):
        one = Slope(span=40, degree=2, axis=Scale.LOG)
        for i in range(60):
            one.handle_bar(_nautilus(1.5 * (1.0 + 2e-4) ** i))
        assert one.fitted is not None
        assert math.isclose(one.fitted.slope, math.log(1.0 + 2e-4), rel_tol=1e-6)

    def test_a_non_positive_price_is_skipped_rather_than_logged(self):
        one = Slope(span=10, degree=2, axis=Scale.LOG)
        one.handle_bar(_nautilus(0.0))
        assert not one.has_inputs

    @pytest.mark.parametrize(("horizon", "looking"), [(0, 0.999), (8, 0.0), (8, 1.5)])
    def test_it_refuses_a_learner_it_cannot_run(self, horizon: int, looking: float):
        with pytest.raises(ValueError, match=r"horizon|looking"):
            Slope(span=40, degree=2, horizon=horizon, looking=looking)


class TestAPathOfAnyLength:
    """`M` points forward, however far `M` is."""

    @staticmethod
    def _trained() -> Slope:
        rng = np.random.default_rng(3)
        trend = 1.10 + np.arange(4000) * 2e-5 + np.cumsum(rng.standard_normal(4000)) * 2e-5
        one = Slope(span=40, degree=2, horizon=8)
        for close in trend:
            one.handle_bar(_nautilus(float(close)))
        return one

    @pytest.mark.parametrize("ahead", [1, 5, 8, 20, 50])
    def test_a_path_is_exactly_that_long(self, ahead: int):
        assert len(self._trained().path(ahead)) == ahead

    def test_an_empty_ask_is_the_learned_horizon(self):
        one = self._trained()
        assert len(one.path()) == one.horizon

    def test_past_the_learned_horizon_it_is_the_bare_curve(self):
        """Measurement up to `corrected_to`, arithmetic after it."""
        one = self._trained()
        beyond = one.horizon + 12
        assert one.gain(beyond) is None
        assert math.isclose(
            one.project(beyond), one.project(beyond, corrected=False), rel_tol=1e-12
        )

    def test_it_says_how_far_the_correction_reaches(self):
        one = self._trained()
        assert one.corrected_to == one.horizon
        assert Slope(span=40, degree=2, horizon=8).corrected_to == 0
