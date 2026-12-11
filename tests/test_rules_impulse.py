"""The impulse port's pure parts, and the one copy it was forced to make.

Everything tested here fails silently in production rather than raising. A
trigger compared against a signed move halves the rule's event rate and reads
as a market that stopped selling; an hour cut read off a nanosecond stamp in
seconds is hour 0 for the next three centuries and never cuts; a rank that
excluded its own statistic would shift the gate by `1/750`; and a coefficient
mistyped into the frozen table changes the firing rate on one feed with nothing
in the diff that looks like it.

**The copy is the reason for the last of those.** `strategies/` may not import
`strategies_old/` - `test_service_boundaries.LAYERS` allows it `indicators` and
the infrastructure packages only - so the frozen HAR had to be retyped, and
`test_the_coefficients_are_productions_row_for_row` is what makes the copy
checkable instead of trusted.

**Not covered here:** `on_bar` itself, the indicator registration and the order
submission, all of which need a `BacktestEngine`. What this file pins is the
arithmetic and the squeeze's causal guard, which are the parts that can be
wrong without anything failing.
"""

from __future__ import annotations

import math

import pytest
from nautilus_trader.model.data import BarType
from nautilus_trader.model.identifiers import InstrumentId

from till_infinity.strategies.impulse import HAR, LAGS, Har, Impulse, ImpulseConfig
from till_infinity.facts.har import HAR as SHARED_HAR
from till_infinity.facts.har import HAR_LAGS as SHARED_LAGS


def built(**kwargs) -> Impulse:
    """An unstarted strategy, which is all the squeeze gate needs.

    `on_start` is not called, so there is no venue, no cache and no
    registration - the gate reads `self.config` and two deques and nothing
    else, which is what makes it testable without an engine.
    """
    config = ImpulseConfig(
        instrument_id=InstrumentId.from_str("EURUSD.SIM"),
        bar_type=BarType.from_str("EURUSD.SIM-15-MINUTE-LAST-EXTERNAL"),
        slow_bar_type=BarType.from_str("EURUSD.SIM-4-HOUR-LAST-EXTERNAL"),
        **kwargs,
    )
    return Impulse(config=config)


def primed(*, rank: float, bins: int = 5, window: int = 5, **kwargs) -> Impulse:
    """A strategy whose squeeze window is full and ranked at stamp 2,000."""
    rule = built(squeeze_window=window, **kwargs)
    rule.stats.extend(float(n) for n in range(bins))
    rule.rank = rank
    rule.ranked_at = 2_000
    return rule


# ------------------------------------------------------------------ the impulse


def test_the_trigger_fires_over_the_multiple_and_not_under_it():
    """The rule's threshold, with the control the repo's test rules ask for.

    Without the second assertion "it refuses" is indistinguishable from "it
    refuses everything", which is how a rule that never trades passes for a
    quiet market.
    """
    assert Impulse.side(move=0.0061, sigma=0.002, mult=3.0) == 1
    assert Impulse.side(move=0.0059, sigma=0.002, mult=3.0) == 0


def test_the_trigger_reads_the_size_of_the_move_and_not_its_sign():
    """A comparison against the signed move would take only the up side.

    It would halve the event rate and leave no error behind - the rule would
    look like a market that had stopped selling - so the symmetry is pinned
    rather than assumed from reading `abs`.
    """
    assert Impulse.side(move=-0.0061, sigma=0.002, mult=3.0) == -1
    assert Impulse.side(move=0.0061, sigma=0.002, mult=3.0) == 1


def test_a_missing_forecast_takes_no_side():
    """`sigma = 0` means *no forecast*, which is not a very small one.

    A run of identical closes produces it on this venue, and treated as a
    small number it would divide a move by nothing and fire on every bar.
    """
    assert Impulse.side(move=0.01, sigma=0.0, mult=3.0) == 0
    assert Impulse.side(move=0.0, sigma=0.002, mult=3.0) == 0


def test_the_hour_is_read_from_a_nanosecond_stamp():
    """`Bar.ts_event` is nanoseconds; a seconds reading never leaves hour 0.

    That is the whole failure: the cut would pass every bar and the rule would
    trade the widest spread of the day with no symptom but the P&L.
    """
    hour = 19 * 3_600 * 1_000_000_000
    assert Impulse.utc_hour(hour) == 19
    assert Impulse.utc_hour(hour + 59 * 60 * 1_000_000_000) == 19
    assert Impulse.utc_hour(hour + 60 * 60 * 1_000_000_000) == 20
    assert Impulse.utc_hour(0) == 0


def test_the_cut_is_four_hours_and_not_five():
    """The rule's "no entries 19:00-23:00 UTC", as the half-open window `[19, 23)`.

    `strategies_old/structure.py` cuts `(19, 20, 21, 22, 23)` on the closed
    reading and this rule cuts four hours, so the constant is the whole
    difference between the two. Pinned because 23:00 is the rollover hour -
    15.4x the median spread - and whether this rule trades it is a decision,
    not an off-by-one.
    """
    assert built().config.no_fill_hours == (19, 20, 21, 22)
    assert 18 not in built().config.no_fill_hours
    assert 23 not in built().config.no_fill_hours


# -------------------------------------------------------------------- the rank


def test_the_rank_counts_the_statistic_it_is_ranking():
    """A trailing rank includes the current bin, so the floor is `1/len`.

    Excluding it would shift every rank down by `1/750` and move the gate - the
    bottom 20% of 750 bins is 150 of them, and the arithmetic has to say which
    150.
    """
    window = [1.0, 2.0, 3.0, 4.0, 5.0]
    assert Impulse.share_at_or_below(1.0, window) == pytest.approx(0.2)
    assert Impulse.share_at_or_below(5.0, window) == pytest.approx(1.0)
    assert Impulse.share_at_or_below(0.5, window) == pytest.approx(0.0)


def test_tied_statistics_rank_together():
    """At or below, not strictly below: a flat market ranks every bin equal.

    A strictly-below rank would read 0.0 on a window of identical statistics
    and admit every bar of a dead market as the quietest bin in 125 days.
    """
    assert Impulse.share_at_or_below(2.0, [2.0, 2.0, 2.0, 2.0]) == pytest.approx(1.0)


def test_a_squeeze_at_the_share_passes_and_one_above_it_is_refused():
    """The gate is `rank <= share`, with its control.

    The expansion is the control the squeeze exists to refuse: without it a
    rule that refused everything would read the same as one that refused
    expansions.
    """
    assert primed(rank=0.20)._slow_declines(2_001) == ""
    assert "bottom 20%" in primed(rank=0.21)._slow_declines(2_001)


def test_an_impulse_cannot_be_admitted_by_the_bin_it_sits_in():
    """**The causal guarantee, and the port's own version of it.**

    Production closes a four-hour bin on the first bar of the next one. Here
    both bars arrive at one `on_bar` and the order between them is the
    engine's, so the rank is stamped with its bin's close and a bar closing at
    that same instant must not use it. A rank read off `stats[-1]` alone would
    pass this bar and the leak would be one impulse in sixteen, in the
    direction that flatters the rule.
    """
    rule = primed(rank=0.20)
    assert rule._slow_declines(2_000) != "", "a bar closing with the bin used it"
    assert rule._slow_declines(1_999) != "", "a bar closing before the bin used it"
    assert rule._slow_declines(2_001) == ""


def test_the_arm_without_the_squeeze_still_waits_for_the_whole_window():
    """`require_squeeze=False` drops the gate, not the warm-up.

    The arm decides whether the slow leg contributes anything, so it has to
    judge the same bars: an arm that started trading 750 bins earlier than the
    rule would be a different detector and the comparison would be worthless.
    """
    loose = built(squeeze_window=5, require_squeeze=False)
    assert "cold window" in loose._slow_declines(2_001)
    loose.stats.extend([1.0, 2.0, 3.0, 4.0, 5.0])
    loose.rank = 0.99
    assert loose._slow_declines(2_001) == ""
    assert "bottom" in primed(rank=0.99)._slow_declines(2_001), "the strict arm still refuses"


# --------------------------------------------------------------- the frozen HAR


def test_the_frozen_har_reproduces_a_forecast_computed_by_hand():
    """The arithmetic, including the smearing factor.

    The regression is on `log|r|`, so exponentiating the fit forecasts the
    geometric mean - 1.6 times too small on these feeds. Without `scale` a
    trigger of 3.0 is an effective 1.9: a silent change to the event rate with
    nothing in the diff that looks like one.
    """
    har = Har(const=-0.5, weights=(0.5, 0.3, 0.2), scale=1.1, until="2026-02-01")
    by_hand = 1.1 * math.exp(
        -0.5 + 0.5 * math.log(0.001) + 0.3 * math.log(0.002) + 0.2 * math.log(0.004)
    )
    assert har.forecast([0.001, 0.002, 0.004]) == pytest.approx(by_hand)


def test_a_component_that_has_no_logarithm_is_no_forecast():
    """Zero rather than a raise, and zero means *none* - `side` refuses on it.

    A dropped component is the other half: the wrong number of parts is a
    warm-up state, not a model with fewer lags, and reweighting the remaining
    two would keep running with a different rule.
    """
    har = Har(const=-0.5, weights=(0.5, 0.3, 0.2), scale=1.1, until="2026-02-01")
    assert har.forecast([0.001, 0.0, 0.004]) == 0.0
    assert har.forecast([0.001, 0.002]) == 0.0


def test_the_coefficients_are_productions_row_for_row():
    """**The copy's guard.** A number retyped by hand fails here.

    `strategies/` cannot import `strategies_old/` - the boundary test allows it
    `indicators` and the infrastructure packages only - so the frozen table had
    to be copied, and a copy nothing compares is a second rule. The feeds, the
    constant, all three weights, the smearing factor and the freeze date each
    have to match, because every one of them moves the forecast and none of
    them moves anything that would raise.

    The reference is `facts/har.py`, which is where the fitted table lives. The
    rule re-exports it rather than holding its own, so this also fails if a
    future edit turns the re-export into a copy.
    """
    assert set(HAR) == set(SHARED_HAR), "the five markets the rule names"
    assert LAGS == SHARED_LAGS, "one hour, one day and one week at 15 minutes"
    for feed, theirs in SHARED_HAR.items():
        mine = HAR[feed]
        assert (mine.const, mine.weights, mine.scale, mine.until) == (
            theirs.const,
            theirs.weights,
            theirs.scale,
            theirs.until,
        ), f"{feed} has drifted from the fitted table in facts/har.py"


def test_the_rules_model_forecasts_what_the_fitted_table_does():
    """The arithmetic as well as the numbers, on a component vector.

    The coefficient test would pass a copy whose `forecast` had been rewritten
    - a sign on the smearing factor, a natural log swapped for a base-ten one -
    so the two models are also compared through the function that uses them.
    """
    parts = [0.0004, 0.0006, 0.0009]
    for feed, theirs in SHARED_HAR.items():
        assert HAR[feed].forecast(parts) == pytest.approx(theirs.forecast(tuple(parts)))


# ------------------------------------------------------------------- the sizing


def test_the_size_is_the_risk_budget_over_the_trigger():
    """1R is the trigger distance, which is what `realised / risk_money` means.

    Pinned against the arithmetic rather than a shape: a size computed against
    anything other than the trigger makes the R this rule reports a different
    unit from the R it is specified in, and nothing says so. **This test is
    what caught a notional cap of 0.25 of equity binding on every FX trade** -
    the budget asks for 25,000 units here and the cap would have granted
    2,083, so the trigger would have decided no size at all.
    """
    assert Impulse.size_for(equity=10_000.0, risk_share=0.005, risk_px=0.002) == pytest.approx(
        0.005 * 10_000.0 / 0.002
    )


def test_a_smaller_trigger_buys_a_larger_position():
    """The budget is money, so the size is inverse in the distance.

    The control for the test above: a size that ignored `risk_px` would pass
    one row and fail this one, and halving the trigger has to double the size
    exactly rather than merely increase it.
    """
    wide = Impulse.size_for(equity=10_000.0, risk_share=0.005, risk_px=0.004)
    narrow = Impulse.size_for(equity=10_000.0, risk_share=0.005, risk_px=0.002)
    assert narrow == pytest.approx(2.0 * wide)


@pytest.mark.parametrize(
    ("equity", "risk_share", "risk_px"),
    [(0.0, 0.005, 0.002), (10_000.0, 0.0, 0.002), (10_000.0, 0.005, 0.0)],
)
def test_no_size_where_the_inputs_permit_none(equity, risk_share, risk_px):
    """Zero, not a division by zero and not a position.

    A cold account and a zero trigger are both real states on this desk - the
    trigger is zero on every bar before the HAR warms - and either reaching
    `make_qty` would be an order sized off a missing number.
    """
    assert Impulse.size_for(equity, risk_share, risk_px) == 0.0


def test_the_shipped_rule_runs_the_numbers_its_name_states():
    """`VI_M15_imp_H4sq`: a 15-minute impulse out of a four-hour squeeze.

    Every test above shrinks the window so a case fits in a suite, and this is
    what stops that shrinking from being how the shipped rule got smaller.
    """
    config = built().config
    assert (config.squeeze_bins, config.squeeze_window, config.squeeze_share) == (24, 750, 0.20)
    assert (config.squeeze_atr, config.impulse_mult, config.hold_bars) == (14, 3.0, 16)
    assert config.require_squeeze, "the squeeze is the rule, and dropping it is the null arm"
