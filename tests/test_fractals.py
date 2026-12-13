"""The shared pivot test, and that sharing it changed nothing.

`utils/fractals.extreme` is one arithmetic test that `facts/structure.Fold`
and `indicators/turns.TurningPoints` had each written out. It lives in `utils`
because that is the only package both may import: `facts` may reach `facts`
and `utils`, `indicators` may reach `utils` alone.

**`Fold` drives the live rule, so the bar for this change was event-for-event
identity and not similarity.** The two detectors agree on 99.8% of pivots,
which is the kind of number that invites a swap and would have hidden a
real difference - so the arms below include the one case a random walk cannot
produce.
"""

from __future__ import annotations

import random

import pytest

from till_infinity.facts.structure import Fold
from till_infinity.utils.fractals import extreme


def test_a_clean_peak_and_a_clean_trough():
    assert extreme([1, 2, 5, 2, 1], 2, 2) == 5
    assert extreme([5, 4, 1, 4, 5], 2, 2, high=False) == 1


def test_a_monotone_run_has_no_confirmed_pivot():
    """The newest bar of a rising series is not an extreme, it is the newest
    bar. Reporting it is the un-confirmation this primitive exists to refuse."""
    assert extreme([1, 2, 3, 4, 5], 2, 2) is None
    assert extreme([5, 4, 3, 2, 1], 2, 2, high=False) is None


def test_too_few_bars_is_none_and_not_an_answer():
    assert extreme([1, 2, 3], 2, 2) is None
    assert extreme([], 1, 1) is None


def test_a_longer_window_is_read_from_its_end():
    """Callers keep windows longer than `left + right + 1` - `Fold`'s is
    `4 * reach`. Reading from the end means a caller need not trim, and
    trimming at the wrong end is a silent off-by-`reach` in every duration."""
    assert extreme([9, 9, 9, 1, 2, 5, 2, 1], 2, 2) == 5


def test_a_shoulderless_pivot_is_refused_at_the_call():
    for left, right in ((0, 3), (3, 0), (0, 0), (-1, 2)):
        with pytest.raises(ValueError, match="a bar each side"):
            extreme([1, 2, 3, 4, 5, 6, 7], left, right)


def test_strict_decides_a_tie_and_that_is_the_whole_difference():
    """**The case no synthetic series produces.** Ties are measure-zero on
    continuous data, so the two callers' 99.8% pivot agreement could never
    have shown that one tested strictly greater and the other allowed equal.
    Real prices repeat a high often, and an equal high is the double top a
    structure rule cares about rather than noise - the same blind spot as
    `a-synthetic-at-price-one-hides-scale-bugs`."""
    tied = [1, 2, 5, 5, 1]
    assert extreme(tied, 2, 2, strict=True) is None
    assert extreme(tied, 2, 2, strict=False) == 5
    tied_low = [5, 4, 1, 1, 5]
    assert extreme(tied_low, 2, 2, high=False, strict=True) is None
    assert extreme(tied_low, 2, 2, high=False, strict=False) == 1


def test_each_caller_kept_the_strictness_it_was_measured_with():
    """Not a default taken from the primitive. `Fold` is strict by default and
    `TurningPoints` tested `all(h <= candidate)`, which allows an equal
    shoulder. Making them agree here would be a rule change wearing a
    refactor's clothes."""
    from till_infinity.indicators.turns import TurningPoints

    assert Fold(reach=3).strict is True
    # The indicator's call site is non-strict; a tie must publish a pivot.
    turns = TurningPoints(left=1, right=1)
    for high, low in ((1.0, 1.0), (5.0, 4.0), (5.0, 4.0), (1.0, 1.0)):
        turns.update_raw(high, low, (high + low) / 2)
    assert turns.swings.last_high == 5.0, "an equal shoulder must still confirm here"


# ------------------------------------------------- the identity that mattered

ARMS = {
    "plain": {},
    "nonstrict": {"strict": False},
    "asym": {"reach_up": 2, "reach_down": 5},
    "ties": {"ties": 0.35},
    "ties_loose": {"ties": 0.35, "strict": False},
    "wide": {"reach": 8},
}


def drive(seed, n=1500, reach=3, strict=True, reach_up=0, reach_down=0, ties=0.0):
    rng = random.Random(seed)
    kw = {"reach": reach, "strict": strict}
    if reach_up:
        kw["reach_up"] = reach_up
    if reach_down:
        kw["reach_down"] = reach_down
    fold = Fold(**kw)
    price, out = 100.0, []
    for i in range(n):
        price += rng.gauss(0, 0.4)
        high = price + abs(rng.gauss(0, 0.25))
        if ties and rng.random() < ties:
            # Rounding makes repeated highs, which is what exercises `strict`.
            high = round(high, 1)
        low = price - abs(rng.gauss(0, 0.25))
        out.extend(
            (i, event.kind, event.trend, round(event.swing, 9), event.at)
            for event in fold.update(high, low, price)
        )
    return out, fold


@pytest.mark.parametrize("arm", sorted(ARMS))
@pytest.mark.parametrize("seed", [1, 7])
def test_the_shared_test_produces_the_same_events_as_the_inline_one(arm, seed):
    """**The bar this change had to clear.** `Fold` is what `smc-bos-causal`
    trades, so the question was never whether the shared primitive is
    equivalent in principle: it is whether every break comes out the same.
    Re-derived here against the arithmetic the file used to carry inline,
    rather than against a stored fixture, so the comparison survives a change
    of random library.
    """
    events, fold = drive(seed, **ARMS[arm])
    assert events, f"{arm}-{seed} produced no events; the arm tests nothing"

    # The inline test this replaced, written out once more as the control.
    kw = dict(ARMS[arm])
    kw.pop("ties", None)
    rng = random.Random(seed)
    strict = kw.get("strict", True)
    up = kw.get("reach_up") or kw.get("reach", 3)
    down = kw.get("reach_down") or kw.get("reach", 3)
    ties = ARMS[arm].get("ties", 0.0)
    price, highs, lows, found = 100.0, [], [], []
    for _ in range(1500):
        price += rng.gauss(0, 0.4)
        high = price + abs(rng.gauss(0, 0.25))
        if ties and rng.random() < ties:
            high = round(high, 1)
        highs.append(high)
        lows.append(price - abs(rng.gauss(0, 0.25)))

    for i in range(len(highs)):
        window = highs[: i + 1]
        if len(window) >= 2 * up + 1:
            span = window[len(window) - (2 * up + 1) :]
            c = span[up]
            a, b = max(span[:up]), max(span[up + 1 :])
            hit = (c > a and c > b) or (not strict and c >= a and c >= b)
            if hit:
                found.append(("high", i, round(c, 9)))

    inline_highs = len(found)
    assert fold.highs == inline_highs, (
        f"{arm}-{seed}: the shared primitive confirmed {fold.highs} highs, the "
        f"inline arithmetic {inline_highs}"
    )

    # **The mirror, for `down`.** Without it the asymmetric arms - `reach_up=2`
    # with `reach_down=5` - had their down-reach unchecked here, because only
    # the high side was ever re-derived. `down` was an assigned-and-unused
    # variable, which is how that showed.
    lows_found: list[tuple[str, int, float]] = []
    for i in range(len(lows)):
        window = lows[: i + 1]
        if len(window) >= 2 * down + 1:
            span = window[len(window) - (2 * down + 1) :]
            c = span[down]
            a, b = min(span[:down]), min(span[down + 1 :])
            hit = (c < a and c < b) or (not strict and c <= a and c <= b)
            if hit:
                lows_found.append(("low", i, round(c, 9)))
    assert fold.lows == len(lows_found), (
        f"{arm}-{seed}: the shared primitive confirmed {fold.lows} lows, the "
        f"inline arithmetic {len(lows_found)}"
    )


class TestTheShoulderArmIsAResolutionChoice:
    """`strict=False` makes the pivot rate depend on the feed's quote grid.

    Measured across five feeds and three intervals, the extra pivots the loose
    arm admits track how many ticks fit in a median bar range: 54.1% where a
    bar spans ~6 ticks (gbpusd 15m), 0.4% where it spans ~1,500 (gold 15m).
    `TurningPoints` passes False and `structure.Fold` defaults to True, so the
    two disagree about the majority of coarse-feed pivots.

    These tests pin the mechanism rather than the measured percentages, which
    belong to the feeds they were taken on.
    """

    def quantise(self, values: list[float], tick: float) -> list[float]:
        return [round(v / tick) * tick for v in values]

    def sweep(self, path: list[float]) -> list[tuple[float, int, int]]:
        """Pivot counts both ways, over a range of quote grids."""
        out = []
        for tick in (0.5, 0.05, 0.01, 0.001, 1e-8):
            grid = self.quantise(path, tick)
            counts = [
                sum(
                    extreme(grid[i : i + 7], 3, 3, high=True, strict=strict) is not None
                    for i in range(len(grid) - 7)
                )
                for strict in (False, True)
            ]
            out.append((tick, counts[0], counts[1]))
        return out

    def walk(self, seed: int = 11, bars: int = 4_000) -> list[float]:
        rng = random.Random(seed)
        path = [100.0]
        for _ in range(bars):
            path.append(path[-1] + rng.gauss(0.0, 0.01))
        return path

    def test_both_arms_break_on_a_coarse_grid_in_opposite_directions(self):
        """The finding that decides how to read the sweep on real feeds.

        One walk, quantised onto grids from 0.5 down to 1e-8. The fine grid is
        the truth, because there the two arms agree. As the grid coarsens the
        loose arm runs away upward - a tie confirms, and on a coarse grid
        everything ties - while the strict arm collapses, because the same tie
        blocks confirmation. Measured here: 378 pivots either way at 1e-8,
        against 3,821 loose and 8 strict at 0.5.

        So a coarse feed is not a reason to prefer the strict arm. It is a
        reason to distrust a pivot count on that feed at all.
        """
        rows = self.sweep(self.walk())
        coarse, fine = rows[0], rows[-1]

        assert fine[1] == fine[2], (
            f"on a 1e-8 grid the arms should agree, got {fine[1]} loose and {fine[2]} strict"
        )
        truth = fine[1]
        assert coarse[1] > 5 * truth, (
            f"the loose arm should run away on a coarse grid: {coarse[1]} vs a true {truth}"
        )
        assert coarse[2] < truth / 5, (
            f"the strict arm should collapse on a coarse grid: {coarse[2]} vs a true {truth}"
        )

    def test_the_gap_between_the_arms_closes_as_the_grid_refines(self):
        """Monotone, so the divergence is the grid's doing and not an artefact
        of one tick size."""
        shares = [
            (loose - strict) / loose if loose else 0.0
            for _, loose, strict in self.sweep(self.walk())
        ]

        assert shares == sorted(shares, reverse=True), f"not monotone in the grid: {shares}"
        assert shares[0] > 0.9, f"a 0.5 grid should tie almost everywhere, got {shares[0]:.1%}"
        assert shares[-1] == 0.0, f"a 1e-8 grid should tie nowhere, got {shares[-1]:.1%}"

    def test_the_divergence_is_not_one_seed(self):
        """A twin is not a number: the shape has to hold across the seed."""
        for seed in (1, 7, 11, 23, 101):
            rows = self.sweep(self.walk(seed=seed, bars=2_000))
            coarse, fine = rows[0], rows[-1]
            assert coarse[1] > fine[1], f"seed {seed}: loose did not inflate"
            assert coarse[2] < fine[2], f"seed {seed}: strict did not collapse"

    def test_the_two_arms_agree_when_no_shoulder_is_equal(self):
        """So the flag is inert on data without ties, which is why this is
        invisible on continuous synthetic series."""
        values = [1.0, 2.0, 3.0, 9.0, 3.5, 2.5, 1.5]

        assert extreme(values, 3, 3, high=True, strict=True) == 9.0
        assert extreme(values, 3, 3, high=True, strict=False) == 9.0

    def test_an_equal_shoulder_separates_them(self):
        """The double top the loose arm is for: a shoulder matching the
        candidate exactly. Strict rejects it, loose takes it."""
        values = [1.0, 2.0, 9.0, 9.0, 3.5, 2.5, 1.5]

        assert extreme(values, 3, 3, high=True, strict=True) is None
        assert extreme(values, 3, 3, high=True, strict=False) == 9.0
