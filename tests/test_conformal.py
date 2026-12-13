"""A band that calibrates itself, and the control that shows it is worth it.

The claim conformal prediction makes is about *coverage*, so every test here
measures a realised rate rather than inspecting a number. A band nobody
counted misses on is not a calibrated band.
"""

from __future__ import annotations

import math
import random

import pytest

from till_infinity.indicators.conformal import (
    Calibration,
    ConformalClasses,
    OnlineConformal,
)


def half_normal(n: int, scale: float, seed: int) -> list[float]:
    rng = random.Random(seed)
    return [abs(rng.gauss(0.0, scale)) for _ in range(n)]


def test_the_band_reaches_the_coverage_it_was_asked_for():
    """The whole claim, measured. 0.1 miscoverage means roughly 90% of scores
    land under the band."""
    c = OnlineConformal(target=0.1, window=200, gamma=0.02)
    for score in half_normal(4000, 1.0, seed=1):
        c.observe(score)
    assert 0.87 < c.coverage < 0.93, f"coverage {c.coverage:.3f} is not near 0.90"


@pytest.mark.parametrize("target", [0.05, 0.1, 0.2])
def test_the_band_tracks_whatever_target_it_is_given(target: float):
    """Not one tuned number. The rate follows the ask across the range a
    stop would plausibly use."""
    c = OnlineConformal(target=target, window=200, gamma=0.02)
    for score in half_normal(4000, 1.0, seed=2):
        c.observe(score)
    assert abs(c.coverage - (1.0 - target)) < 0.04, f"{target}: got {c.coverage:.3f}"


def test_the_adaptation_survives_a_regime_change_where_a_fixed_quantile_does_not():
    """**The reason this is adaptive and not a rolling quantile.**

    Conformal prediction's guarantee needs exchangeability, and volatility
    clustering is the one thing markets most reliably violate. The control is
    the same data through a frozen quantile: it under-covers the violent half
    because it was fitted on the calm one, and the adaptive version does not.
    Without this contrast the extra parameter would be unjustified.
    """
    scores = half_normal(3000, 1.0, seed=3) + half_normal(3000, 6.0, seed=4)

    live = OnlineConformal(target=0.1, window=250, gamma=0.05)
    frozen_band = sorted(half_normal(3000, 1.0, seed=3))[int(3000 * 0.9)]
    frozen_missed = 0
    for score in scores:
        live.observe(score)
        frozen_missed += score > frozen_band

    frozen_coverage = 1.0 - frozen_missed / len(scores)
    assert frozen_coverage < 0.75, (
        f"the frozen control covered {frozen_coverage:.3f}; if it holds up there is "
        "no regime change here and this test proves nothing"
    )
    assert live.coverage > 0.85, f"the adaptive band covered only {live.coverage:.3f}"
    assert live.coverage - frozen_coverage > 0.10


def test_a_score_is_judged_against_the_band_that_preceded_it():
    """**The no-lookahead rule.** The band a miss is counted against must be
    the one a caller could have acted on, so the score joins the window only
    after it has been scored. Appending first is the
    `a-centred-smoother-is-worth-a-third-of-an-atr` defect: t=56.6 with the
    future and t=0.0 without."""
    c = OnlineConformal(target=0.1, window=50, gamma=0.02)
    for _ in range(40):
        c.observe(1.0)
    before = c.band
    # A score far above the band must count as a miss. If it were appended
    # first it could raise the band it is compared against.
    missed_before = c.state.missed
    c.observe(100.0)
    assert c.state.missed == missed_before + 1, "a 100 against a band of 1 is a miss"
    assert before == pytest.approx(1.0)


def test_the_band_is_not_a_number_before_it_is_ready():
    """Ten observations is not a quantile. `nan` says so; a float read off
    three scores would be acted on."""
    c = OnlineConformal(target=0.1, window=250)
    assert math.isnan(c.band)
    assert math.isnan(c.coverage), "coverage of nothing is not 1.0"
    for _ in range(5):
        c.observe(1.0)
    assert math.isnan(c.band), "five scores is still not a quantile"


def test_a_zero_step_is_refused_because_it_is_a_different_method():
    """`gamma=0` freezes alpha and throws away the only thing that survives
    non-exchangeability, leaving a rolling quantile wearing conformal's
    name. Refused rather than silently accepted."""
    with pytest.raises(ValueError, match="not adaptive"):
        OnlineConformal(gamma=0.0)


@pytest.mark.parametrize("target", [0.0, 1.0, -0.1, 1.5])
def test_a_miscoverage_rate_outside_the_unit_interval_is_refused(target: float):
    with pytest.raises(ValueError, match="strictly inside"):
        OnlineConformal(target=target)


def test_a_negative_or_absent_score_is_ignored_rather_than_folded():
    """An excursion is non-negative by construction, so a negative one is a
    caller bug. Folding it would move the quantile with a number that cannot
    happen."""
    c = OnlineConformal(target=0.1, window=50)
    for _ in range(20):
        c.observe(1.0)
    seen = c.state.seen
    c.observe(-1.0)
    c.observe(math.nan)
    assert c.state.seen == seen, "neither should have been scored"


def test_a_refused_score_is_counted_so_the_refusal_is_detectable():
    """Ignoring is right; ignoring **silently** is what cost an afternoon.

    A caller that negated its score instead of reflecting it fed this nothing:
    every score was refused, `ready` stayed False for the whole run, and the
    rule fell back to its fixed threshold on every bar - which is
    indistinguishable from the feature being switched off.

    `nan` is not counted, because it is routine during warm-up and a counter
    that moved on it would say nothing.
    """
    c = OnlineConformal(target=0.1, window=50)
    assert c.refused == 0
    for _ in range(5):
        c.observe(-1.0)
    assert c.refused == 5, "a refused score left no trace"
    c.observe(math.nan)
    assert c.refused == 5, "nan is routine and must not be counted as a bug"
    c.observe(1.0)
    assert c.refused == 5, "a valid score must not be counted"


def test_the_refusal_count_does_not_survive_a_restart():
    """It counts a sign error in the code, not a fact about the market.

    `Calibration` holds what a restart must keep - alpha and the counts - and
    `test_what_a_restart_keeps_is_the_adaptation_and_not_the_window` pins those
    three fields exactly. A refusal count belongs outside it: carrying one
    across a deploy would attribute an old bug to new code.
    """
    assert "refused" not in Calibration.__dataclass_fields__
    assert OnlineConformal(target=0.1).refused == 0


def test_what_a_restart_keeps_is_the_adaptation_and_not_the_window():
    """`Calibration` holds alpha and the counts. The score window is bounded
    by a constructor argument, and a persisted deque with a parameterised
    bound comes back unbounded - `restore-drops-deque-maxlen`. Losing the
    window costs a warm-up; losing alpha loses the adaptation."""
    fields = set(Calibration.__dataclass_fields__)
    assert fields == {"alpha", "seen", "missed"}, fields


# ---- the prediction set ----


def test_the_set_covers_the_outcome_at_the_rate_asked_for():
    rng = random.Random(5)
    truth = ["holding"] * 7 + ["trap"] * 2 + ["flip"] * 1
    s = ConformalClasses(classes=("trap", "flip", "holding"), target=0.1)
    for _ in range(3000):
        s.observe("up", rng.choice(truth))
    assert 0.86 < s.coverage < 0.94, f"coverage {s.coverage:.3f}"


def test_the_set_is_smaller_than_the_whole_space_so_it_says_something():
    """**The guard against a vacuous answer.** A set containing every class
    always covers and is worth nothing. The value is in how often it is
    smaller than the full set."""
    rng = random.Random(6)
    truth = ["holding"] * 9 + ["trap"] * 1
    s = ConformalClasses(classes=("trap", "flip", "holding"), target=0.1)
    sizes = []
    for _ in range(3000):
        s.observe("up", rng.choice(truth))
        sizes.append(len(s.predict("up")))
    mean = sum(sizes) / len(sizes)
    assert mean < 2.5, f"mean set size {mean:.2f} of 3 is barely narrower than everything"


def test_an_unseen_context_is_uniform_rather_than_confident():
    """The only honest prior. A tally of nothing that named a favourite would
    have the first sets be a guess from no data."""
    s = ConformalClasses(classes=("trap", "flip", "holding"))
    shares = s.probabilities("never-seen")
    assert shares == {c: pytest.approx(1 / 3) for c in ("trap", "flip", "holding")}


def test_a_ready_set_is_never_empty():
    """An empty set reads as "no outcome is possible" when it means "the band
    is too tight to name one". The most likely class is the floor."""
    s = ConformalClasses(classes=("trap", "flip", "holding"), target=0.4, gamma=0.2)
    for _ in range(500):
        s.observe("up", "holding")
    assert s.predict("up"), "ready and empty is not a statement a caller can read"


def test_the_set_is_conditional_because_an_unconditional_one_is_a_base_rate():
    """`pooled-medians-invert-subgroups`: a pooled median agreed with a claim
    its own subgroups refuted. Two contexts with opposite outcomes must give
    different sets, or the conditioning does nothing."""
    s = ConformalClasses(classes=("trap", "flip", "holding"), target=0.2)
    for _ in range(600):
        s.observe("up", "holding")
        s.observe("down", "trap")
    up, down = s.probabilities("up"), s.probabilities("down")
    assert up["holding"] > 0.9, "a rising ordering held its breaks"
    assert down["trap"] > 0.9, "a falling one trapped them"
    assert s.predict("up") != s.predict("down"), "the context changed nothing"


def test_one_class_is_refused():
    with pytest.raises(ValueError, match="says nothing"):
        ConformalClasses(classes=("flip",))


# ---- per-class coverage, which a single pooled band cannot give ----


def imbalanced(rng: random.Random, hold: float) -> str:
    """Three classes whose majority share is `hold`, the rest split 60/40."""
    rest = 1.0 - hold
    return rng.choices(("holding", "trap", "flip"), weights=(hold, rest * 0.6, rest * 0.4))[0]


def test_every_class_is_covered_at_the_rate_asked_for_not_just_the_commonest():
    """**The defect this replaced.** A single pooled band admits a class iff
    `1 - p(c) <= band`, and the band is the (1 - target) quantile of the
    realised scores - 84% of which were the majority's. So the band landed
    just past the majority's cumulative share and every rarer class was
    excluded by arithmetic: measured on these shares, holding 100.0%, trap
    57.3%, **flip 6.0%**, with a marginal 90.0% that was entirely the
    majority's.
    """
    rng = random.Random(5)
    s = ConformalClasses(classes=("trap", "flip", "holding"), target=0.1)
    for _ in range(12_000):
        s.observe("up", imbalanced(rng, 0.842))

    for name in ("holding", "trap", "flip"):
        got = s.coverage_of(name)
        assert 0.80 < got < 0.99, f"{name} covered {got:.1%} against a 90% target"


def test_the_marginal_figure_is_reported_beside_the_per_class_one():
    """Because a marginal figure over imbalanced classes is the majority's
    figure, and reading it alone is how 6% coverage looked like 90%."""
    rng = random.Random(9)
    s = ConformalClasses(classes=("trap", "flip", "holding"), target=0.1)
    for _ in range(6_000):
        s.observe("up", imbalanced(rng, 0.842))

    assert 0.85 < s.coverage < 0.95
    assert not math.isnan(s.width), "width is unreported, so a vacuous set reads as a good one"
    assert 1.0 <= s.width <= 3.0


def test_the_width_is_the_price_of_covering_a_rare_class_and_is_reported():
    """Covering a 6% class nine times in ten means admitting nearly
    everything. That width is the measurement, not a defect of it - so it has
    to be legible rather than hidden behind a coverage number."""
    rng = random.Random(13)
    narrow = ConformalClasses(classes=("trap", "flip", "holding"), target=0.1)
    wide = ConformalClasses(classes=("trap", "flip", "holding"), target=0.1)
    for _ in range(6_000):
        narrow.observe("up", "holding" if rng.random() < 0.99 else "trap")
        wide.observe("up", imbalanced(rng, 0.50))

    assert narrow.width < wide.width, (
        f"a near-certain outcome should give narrower sets than a balanced one: "
        f"{narrow.width:.2f} vs {wide.width:.2f}"
    )


def test_a_class_that_never_happens_is_excluded_rather_than_admitted_forever():
    """It has no band of its own and cannot be given a guarantee, so it falls
    back to the pooled quantile. Admitting it outright would widen every set
    for the one reason that is not evidence: never having seen it."""
    rng = random.Random(17)
    s = ConformalClasses(classes=("trap", "flip", "holding"), target=0.1)
    for _ in range(3_000):
        s.observe("up", "holding" if rng.random() < 0.9 else "trap")

    assert math.isnan(s.coverage_of("flip")), "flip happened, so this tests the wrong thing"
    assert s.width < 2.5, f"a never-seen class is widening every set: width {s.width:.2f}"


def test_coverage_of_an_unseen_class_is_nan_rather_than_zero_or_one():
    """Three different states - covered, not covered, never happened - and
    collapsing the third into either of the others would read as a result."""
    s = ConformalClasses(classes=("trap", "flip", "holding"))

    assert math.isnan(s.coverage_of("flip"))
    assert math.isnan(s.coverage_of("not-a-class"))
    assert math.isnan(s.coverage)
