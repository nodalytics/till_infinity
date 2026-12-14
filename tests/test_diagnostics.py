"""Expectancy and profit factor: reported, never gated on.

The design question behind this file was "can we have PSR and DSR for profit
factor and expectancy too?" The answer is partly:

* **Expectancy, yes and nearly free** - it is a mean, so its standard error is
  `sd/sqrt(n)` whatever the shape of the returns, where a Sharpe's carries skew
  and kurtosis terms because it is a *ratio*. But it is **not independent**:
  `sharpe = expectancy / sd`, so deflating both corrects the same quantity
  twice.
* **Profit factor, only by bootstrap** - a ratio of two sums of positives, with
  no usable closed-form standard error and undefined when there are no losses,
  which is the regime where a strategy looks best.

And the part that decided the shape: the correction applies **once, to the whole
search**. Four correlated statistics with four thresholds gives an effective
trial count nobody can compute. The desk's record is explicit - several
candidates passed DSR, PBO and SPA, and what exposed them was surrogates and an
hourly breakdown. More metrics did not help; a different *kind* of test did.
"""

from __future__ import annotations

import pytest

from till_infinity.node.evaluate import metrics
from till_infinity.node.evaluate.statistics import DIAGNOSTICS, GATES

#: A sample with a real edge and real losses: 0.35R mean, PF 1.7.
SAMPLE = [1.8, -1.0, 2.0, -1.0, -1.0, 1.5, -1.0, 2.2, -1.0, 1.0] * 12


# --------------------------------------------------------------- expectancy


def test_expectancy_is_the_mean_in_r():
    """And an empty record is 0.0 rather than an error: a strategy that has
    not traded has an expectancy of nothing, which a report can print."""
    assert metrics.expectancy(SAMPLE) == pytest.approx(0.35)
    assert metrics.expectancy([]) == 0.0


def test_a_probability_on_the_expectancy_needs_no_shape_assumption():
    """A mean's standard error is `sd/sqrt(n)` by the central limit theorem,
    where a Sharpe's needs the third and fourth moments."""
    assert metrics.probabilistic_expectancy(SAMPLE) > 0.99
    # And against a threshold it is strictly lower.
    assert metrics.probabilistic_expectancy(
        SAMPLE, benchmark=0.2
    ) < metrics.probabilistic_expectancy(SAMPLE)


def test_a_constant_series_has_an_expectancy_but_has_shown_nothing():
    """`moments` raises here because *a Sharpe* needs a denominator. An
    expectancy does not - so the guard comes first, and the answer is 0.0
    rather than 1.0: no variation has not demonstrated certainty, and rounding
    it to certainty is how one lucky trade becomes a track record.
    """
    assert metrics.expectancy([1.0] * 20) == pytest.approx(1.0)
    assert metrics.probabilistic_expectancy([1.0] * 20) == 0.0
    assert metrics.probabilistic_expectancy([1.0]) == 0.0


def test_the_expectancy_probability_tracks_the_sharpe_probability():
    """**The non-independence, measured - which is why it is not registered.**

    `sharpe = expectancy / sd`, so these two are the same evidence differently
    scaled, and on a real sample they agree to three decimals. The function
    stays in `metrics.py`, documented; the *statistic* does not, because a
    probability looks like a test result and 0.997 printed beside 0.997 reads
    as two confirmations.
    """
    psr = metrics.probabilistic_sharpe(SAMPLE)
    pe = metrics.probabilistic_expectancy(SAMPLE)
    assert abs(psr - pe) < 0.01, f"PSR {psr} vs P_Expectancy {pe}"


def test_the_redundant_probability_is_not_registered_but_the_number_is():
    """Redundant descriptions yes, redundant probabilities no."""
    assert "Expectancy" in DIAGNOSTICS
    assert "P_Expectancy" not in DIAGNOSTICS
    assert "P_Expectancy" not in GATES


# ------------------------------------------------------- the payoff split


#: Same question, opposite structure: 70% at +0.5R against 30% at +3.0R.
TIGHT = ([0.5] * 7 + [-1.0] * 3) * 12
WIDE = ([3.0] * 3 + [-1.0] * 7) * 12


def test_the_payoff_split_is_not_in_the_sharpe():
    """Two series at a similar Sharpe with opposite structure.

    This is what makes the win rate worth reporting: the Sharpe fixes roughly
    one combination of `(win rate, payoff)` and leaves the other direction
    open, and the open direction sets the Kelly fraction, the sizing, and how
    long a losing run lasts before the account is in trouble.
    """
    assert metrics.win_rate(TIGHT) == pytest.approx(0.7)
    assert metrics.win_rate(WIDE) == pytest.approx(0.3)
    assert metrics.payoff(TIGHT) == pytest.approx(0.5)
    assert metrics.payoff(WIDE) == pytest.approx(3.0)
    # Similar Sharpe, and within a factor of two of each other.
    assert 0.5 < metrics.sharpe(TIGHT) / metrics.sharpe(WIDE) < 2.0


def test_the_win_rate_probability_disagrees_with_the_psr_in_ordering():
    """**The proof of independence.** A rescaling cannot disagree with what it
    rescales, and these order the two series opposite ways."""
    assert metrics.probabilistic_sharpe(TIGHT) < metrics.probabilistic_sharpe(WIDE)
    assert metrics.probabilistic_win_rate(TIGHT) > metrics.probabilistic_win_rate(WIDE)


def test_the_win_rate_null_is_a_coin_rather_than_an_absence():
    """A 30% win rate at a 3R payoff is a good strategy, so the benchmark is
    0.5 and a low number is not a failure - it is half a description."""
    assert metrics.probabilistic_win_rate(SAMPLE) == pytest.approx(0.5, abs=0.01)
    assert metrics.probabilistic_win_rate(SAMPLE, benchmark=0.3) > 0.9


def test_a_scratch_counts_on_neither_side():
    """A flat trade is neither won nor lost, and calling it a loss understates
    a strategy that scratches often."""
    assert metrics.win_rate([1.0, -1.0, 0.0, 0.0]) == pytest.approx(0.5)
    assert metrics.win_rate([0.0, 0.0]) is None


def test_payoff_is_none_where_either_side_is_empty():
    """A payoff needs both sides to divide. Zero would read as a strategy with
    no reward rather than one with no losses yet, and the no-losses case is
    where a short sample looks best."""
    assert metrics.payoff([1.0, 2.0]) is None
    assert metrics.payoff([-1.0, -2.0]) is None
    assert metrics.win_rate([]) is None
    assert metrics.probabilistic_win_rate([]) == 0.0


# ------------------------------------------------------------ profit factor


def test_a_profit_factor_with_no_losses_is_none_rather_than_infinite():
    """It is undefined there, and that regime - a short sample, a quiet
    period, a lucky run - is exactly where a strategy looks best. `inf` would
    put it top of any ranking."""
    assert metrics.profit_factor([1.0, 2.0, 3.0]) is None
    assert metrics.log_profit_factor([1.0, 2.0, 3.0]) is None
    assert metrics.profit_factor(SAMPLE) == pytest.approx(1.7, rel=1e-3)


def test_the_interval_is_bootstrapped_because_there_is_no_closed_form():
    """The delta method needs a derivative at the denominator, and the
    denominator is a sum of losses that approaches zero exactly where the
    estimate matters most."""
    got = metrics.profit_factor_interval(SAMPLE, draws=400, seed=1)
    assert got is not None
    low, high = got
    assert low < 1.7 < high, got
    assert low > 0.0, "a profit factor cannot be negative"


def test_the_interval_is_reproducible_for_a_given_seed():
    """A bootstrap whose answer moves between two calls on one sample cannot
    be compared across candidates, which is the only thing the ladder does
    with it."""
    a = metrics.profit_factor_interval(SAMPLE, draws=200, seed=7)
    b = metrics.profit_factor_interval(SAMPLE, draws=200, seed=7)
    assert a == b


def test_no_interval_where_most_resamples_have_no_losses():
    """A statement about the sample rather than a wide interval."""
    assert metrics.profit_factor_interval([1.0, 2.0, 3.0], draws=100) is None
    assert metrics.profit_factor_interval([1.0], draws=100) is None


def test_a_clustered_record_gets_a_wider_interval_than_an_independent_draw():
    """**Trade outcomes cluster, and an i.i.d. draw narrows the interval by
    assuming that away.** Which is the direction that costs money: a confident
    interval around a profit factor is what a search uses to decide a
    candidate is real.

    `block` is the mean run length the resample preserves, so `block=1` *is*
    the i.i.d. bootstrap - `stationary_bootstrap` draws a fresh index with
    probability `1/block`. The series below is the extreme clustered case,
    sixty-four wins then sixty-four losses, where an independent draw always
    sees about half of each and a long block sees mostly one. Widths at seed 7
    over 600 draws: 1.92, 3.20, 7.17, 12.31. The shipped default of
    `block=10` reads 8.88, which is 4.6 times the independent one.

    This replaced `assert "stationary_bootstrap" in inspect.getsource(...)`,
    which asserted that a line existed rather than that it ran.
    """
    clustered = [3.0] * 64 + [-1.0] * 64

    def width(**kwargs) -> float:
        got = metrics.profit_factor_interval(clustered, draws=600, seed=7, **kwargs)
        assert got is not None
        return got[1] - got[0]

    widths = [width(block=block) for block in (1, 2, 8, 32)]
    assert widths == sorted(widths), widths
    assert widths[0] < widths[-1] / 4, widths
    # The default is not a fourth reading of the same thing: it pins that the
    # shipped call is the dependent one, which is the property under test.
    assert width() > 3 * widths[0]


# ------------------------------------------------------------- the gate split


def test_exactly_one_statistic_gates():
    """The correction applies once to the whole search. A second gate makes the
    effective trial count uncomputable."""
    assert GATES == ("DSR",)


def test_no_diagnostic_is_also_a_gate():
    """A statistic in both lists would be reported as a description and
    enforced as a threshold, and only one of those is a decision."""
    assert not set(GATES) & set(DIAGNOSTICS)


def test_every_registered_statistic_is_declared_as_one_or_the_other():
    """A statistic in neither list is one nobody decided the status of."""
    import pandas as pd
    from nautilus_trader.analysis.analyzer import PortfolioAnalyzer

    from till_infinity.node.evaluate.statistics import register

    analyzer = PortfolioAnalyzer()
    # Everything supplied, because two of these register conditionally - `DSR`
    # on having trials and the two ratios on having a benchmark. Registering
    # them unconditionally would put always-empty columns in every report.
    register(
        analyzer,
        trial_sharpes=[0.4, 0.9, -0.2, 1.4, 0.1, 0.7, -0.5, 1.1],
        benchmark=pd.Series([0.0, 0.0, 0.0, 0.0]),
        trial_ratios=[0.2, -0.1, 0.4, 0.05],
    )
    declared = set(GATES) | set(DIAGNOSTICS)
    assert set(analyzer._statistics) == declared, set(analyzer._statistics) ^ declared


def test_the_deflation_undoes_a_confident_psr():
    """What the gate is for, in one assertion.

    The sample's PSR is above 0.997 - near certainty on its own - and eight
    trials deflate it to effectively zero. A diagnostic that reported 0.997
    beside it would be true and misleading, which is why the gate reads the
    deflated one.
    """
    trials = [0.4, 0.9, -0.2, 1.4, 0.1, 0.7, -0.5, 1.1]
    assert metrics.probabilistic_sharpe(SAMPLE) > 0.997
    assert metrics.deflated_sharpe(SAMPLE, trials) < 0.01


# ---------------------------------------- the information ratio, and deflating it


def series(values, start="2026-01-01"):
    import pandas as pd

    return pd.Series(values, index=pd.date_range(start, periods=len(values), freq="D"))


RETURNS = [0.01, -0.005, 0.02, 0.015, -0.01, 0.03, 0.004, -0.002]
BOOK = [0.005, -0.002, 0.01, 0.012, -0.004, 0.02, 0.003, -0.001]


def test_an_information_ratio_against_zero_is_the_sharpe():
    """**Which is the whole reason the benchmark has no default.** An IR
    reported against nothing is one statistic counted twice under two names,
    and a reader seeing both would reasonably believe two things had been
    checked.

    Asserted as an exact identity rather than approximately, because it is one:
    the IR is the Sharpe of `returns - benchmark`, and subtracting zero is a
    no-op.
    """
    from till_infinity.node.evaluate.statistics import InformationRatio

    against_zero = InformationRatio(series([0.0] * len(RETURNS)))
    assert against_zero.calculate_from_returns(series(RETURNS)) == round(metrics.sharpe(RETURNS), 6)


def test_no_benchmark_is_refused_rather_than_defaulted():
    """The default that suggests itself is zero, and zero makes it the Sharpe.
    So it answers nothing instead of answering a different question."""
    from till_infinity.node.evaluate.statistics import InformationRatio

    assert InformationRatio().calculate_from_returns(series(RETURNS)) is None


def test_the_ratio_against_the_book_is_a_different_reading():
    """ "Does this desk beat the others" is what an IR answers and a Sharpe
    cannot. The two differ here, which is the only thing that makes it worth
    reporting."""
    from till_infinity.node.evaluate.statistics import InformationRatio

    against_book = InformationRatio(series(BOOK)).calculate_from_returns(series(RETURNS))
    assert against_book != pytest.approx(metrics.sharpe(RETURNS))
    assert against_book == pytest.approx(metrics.information_ratio(RETURNS, BOOK), abs=1e-6)


def test_a_benchmark_is_aligned_on_the_index_and_not_by_position():
    """Two series from one run differ in length wherever one strategy traded a
    day another sat out. Lined up by position that compares Tuesday's return
    against Wednesday's benchmark - a window mismatch reported as a difference
    in skill."""
    from till_infinity.node.evaluate.statistics import InformationRatio

    full = series(RETURNS)
    # The same benchmark, offset by three days: only five days overlap.
    shifted = series(BOOK, start="2026-01-04")
    found = InformationRatio(shifted).calculate_from_returns(full)
    overlap = metrics.information_ratio(RETURNS[3:], BOOK[:5])
    assert found == pytest.approx(overlap, abs=1e-6)


def test_a_length_mismatch_is_refused_in_the_arithmetic():
    """The statistic aligns, so this is the layer below: handed two unaligned
    lists directly, it raises rather than truncating. Padding or trimming one
    would measure a window mismatch."""
    with pytest.raises(ValueError, match="an information ratio needs them aligned"):
        metrics.information_ratio(RETURNS, BOOK[:4])


def test_a_strategy_that_tracks_its_benchmark_exactly_has_no_ratio():
    """A constant active return has no standard deviation to divide by. That
    is not a failure - it is a strategy that *is* its benchmark - so it reports
    nothing rather than raising."""
    from till_infinity.node.evaluate.statistics import InformationRatio

    same = series(RETURNS)
    assert InformationRatio(same).calculate_from_returns(same) is None


def test_the_tracking_error_is_reported_in_its_own_right():
    """It is the half a person can act on: a high ratio off a tiny tracking
    error is a strategy that barely deviates, which is a different thing to
    own from one that deviates a lot and is right."""
    # 0.005430 is this fixture's own computed value, not a measured fact from
    # any market - it is here so the second assertion's identity has an anchor.
    assert metrics.tracking_error(RETURNS, BOOK) == pytest.approx(0.005430, abs=1e-5)
    assert metrics.tracking_error(RETURNS, [0.0] * len(RETURNS)) == pytest.approx(
        metrics.moments(RETURNS)[1], abs=1e-9
    )


def test_the_deflated_ratio_against_zero_is_the_deflated_sharpe():
    """**The identity that proves the delegation is right.** A deflated IR is
    the deflated Sharpe on a differenced series, so writing the PSR algebra
    out again would have been a second copy of a formula to drift from the
    first."""
    from till_infinity.node.evaluate.statistics import DeflatedInformationRatio

    trials = [0.1, -0.2, 0.35, 0.05, -0.1, 0.22]
    zero = series([0.0] * len(RETURNS))
    found = DeflatedInformationRatio(zero, trials).calculate_from_returns(series(RETURNS))
    assert found == round(metrics.deflated_sharpe(RETURNS, trials), 6)


def test_the_deflated_ratio_is_a_probability_and_not_a_smaller_ratio():
    """**The two cannot be ordered, which is the trap in the name.**

    This test used to be called `test_the_deflated_ratio_is_below_the_
    undeflated_one`, and it never asserted that - because it is not true. On
    the fixtures here the plain ratio reads 0.437 and the deflated one 0.629,
    so the deflated figure is the *larger* number. Deflating a ratio does not
    return a ratio: `DIR` is the probability that the true information ratio
    beats the benchmark once the search is paid for, and comparing it against
    the ratio itself is comparing a probability with a slope.

    So what is held here is the type and the range, plus the one ordering that
    does exist: eight trials buy less than certainty.
    """
    from till_infinity.node.evaluate.statistics import DeflatedInformationRatio, InformationRatio

    book = series(BOOK)
    plain = InformationRatio(book).calculate_from_returns(series(RETURNS))
    trials = [0.1, -0.2, 0.35, 0.05, -0.1, 0.22, 0.4, -0.05]
    deflated = DeflatedInformationRatio(book, trials).calculate_from_returns(series(RETURNS))
    assert 0.0 <= deflated <= 1.0
    assert plain > 0.0
    # Measured at 0.629. Strictly below 1.0, which the bound above permits and
    # the sentence above it claimed: a search of eight trials cannot leave a
    # certainty behind.
    assert deflated < 1.0


def test_the_deflated_ratio_refuses_without_a_benchmark_or_without_trials():
    """Neither has a defensible default: no benchmark makes it `DSR`, and no
    trials makes it `PSR`. Defaulting either would give a third name to a
    statistic that is already reported."""
    from till_infinity.node.evaluate.statistics import DeflatedInformationRatio

    book = series(BOOK)
    assert (
        DeflatedInformationRatio(None, [0.1, 0.2]).calculate_from_returns(series(RETURNS)) is None
    )
    assert DeflatedInformationRatio(book, [0.1]).calculate_from_returns(series(RETURNS)) is None
    assert DeflatedInformationRatio(book, []).calculate_from_returns(series(RETURNS)) is None


def test_both_ratios_are_diagnostics_and_neither_is_a_gate():
    """`DSR` is the gate. A second gate on the same algebra over a differenced
    series would count one piece of evidence twice, which is why every other
    reading here is a diagnostic.

    `DIR` earns a place in `GATES` the day a benchmark series is routinely
    available at promotion time, and this test is where that decision gets
    made rather than drifted into.
    """
    assert "InfoRatio" in DIAGNOSTICS
    assert "DIR" in DIAGNOSTICS
    assert GATES == ("DSR",)


def test_live_build_registers_the_statistics_on_the_portfolio() -> None:
    """The live node attaches our metrics, so a report is not silently empty.

    This is the regression test for a defect that lasted as long as the module:
    every statistic in `node/statistics.py` was built, wrapped as a Nautilus
    `PortfolioStatistic` and registered inside `statistics.register` - and
    `register` was called by the test suite and by nothing else, so none of
    them appeared on any run. The module docstring claimed the opposite.

    Asserting on `build()`'s source rather than standing a node up: a
    `TradingNode` needs the venue factories and the environment, and a test
    that needs those is a test nobody runs. What makes this one bite is the
    name - if `register` is renamed or the call is removed, this fails.
    """
    import inspect

    from till_infinity.node import live

    source = inspect.getsource(live.build)
    assert "statistics.register(" in source, (
        "live.build() no longer registers the portfolio statistics, so PSR, the "
        "minimum track record, expectancy, the profit factor, the win rate, the "
        "payoff and P_WinRate will report on nothing"
    )


def test_register_attaches_every_statistic_without_a_benchmark() -> None:
    """`register` with no benchmark and no trials still attaches eight figures.

    The two it leaves out need context a single run does not have - the DSR
    needs the trial Sharpes, the IR needs a benchmark - and both refuse rather
    than report an undeflated or benchmark-free number under a name that
    implies one.
    """
    from nautilus_trader.analysis.analyzer import PortfolioAnalyzer

    from till_infinity.node.evaluate import statistics

    analyzer = PortfolioAnalyzer()
    statistics.register(analyzer)
    attached = (
        "SR_period",
        "PSR",
        "MinTRL",
        "Expectancy",
        "ProfitFactor",
        "WinRate",
        "Payoff",
        "P_WinRate",
    )
    for name in attached:
        assert analyzer.statistic(name) is not None, f"{name} was not attached"
    assert analyzer.statistic("DSR") is None, "the DSR needs trial Sharpes"
    assert analyzer.statistic("InfoRatio") is None, "an IR needs a benchmark"


def test_book_relative_benchmarks_a_desk_against_the_others() -> None:
    """An IR against the rest of the book, which is the only benchmark here.

    Three desks that differ in **mean**, which is what an IR ranks on. The
    first fixture tried here was mean-zero on every desk, so every IR was
    legitimately 0.0 and the test failed for its own reason rather than the
    code's - a reminder that a fixture has to carry the structure the assertion
    is about.
    """
    from till_infinity.node.evaluate import statistics

    good = [0.03, 0.01, 0.03, 0.01, 0.03, 0.01]
    middling = [0.01, 0.00, 0.01, 0.00, 0.01, 0.00]
    poor = [-0.02, -0.01, -0.02, -0.01, -0.02, -0.01]
    ratios = statistics.book_relative([good, middling, poor])
    assert ratios[0] > ratios[1] > ratios[2], f"the book order is wrong: {ratios}"
    assert ratios[2] < 0.0, "a desk below the rest of the book scores negative"
    # The same three against a zero benchmark are Sharpes, and they order the
    # same way - so the ordering alone would not show the benchmark was used.
    # The magnitudes must differ, and that is what this asserts.
    sharpes = [metrics.sharpe(one) for one in (good, middling, poor)]
    assert ratios != pytest.approx(sharpes), "a book-relative IR is not a Sharpe"


def test_the_declared_oms_type_matches_the_account_margin_mode() -> None:
    """Nautilus must model this account the way the broker runs it.

    **The guard for a drift that cost real money.** `MT5ExecutionClient`
    declared `OmsType.NETTING` while the terminal answers `margin_mode: 2`,
    `ACCOUNT_MARGIN_MODE_RETAIL_HEDGING`. On a hedging account a market order
    on the opposite side does not close anything - it opens a second position
    facing the other way - and the venue's own docstring named the netting
    declaration as "the expensive half": the engine nets the fill, believes it
    is flat, and the broker is left holding a position with no stop, no target
    and no rule watching it.

    The closing route was fixed on 2026-11-11 (`Bridge.close_position` with the
    ticket) and the declaration was left behind. Measured on the live desk,
    2026-11-19: **8 `PositionOpened` events and 0 `PositionClosed`, ever.**

    This asserts the pair together so they cannot drift again. If the broker is
    ever moved to a netting account, `margin_mode` becomes 0 or 1 and this test
    is the thing that says the declaration has to follow.
    """
    import inspect

    from nautilus_trader.model.enums import OmsType

    from till_infinity.venues.mt5 import execution

    source = inspect.getsource(execution.MT5ExecutionClient.__init__)
    assert "OmsType.HEDGING" in source, (
        "this account answers margin_mode 2 (hedging), so the client must declare "
        "OmsType.HEDGING - under NETTING the engine nets an opposite-side fill, "
        "believes it is flat, and leaves the broker holding an unwatched position"
    )
    assert "OmsType.NETTING" not in source
    assert OmsType.HEDGING is not OmsType.NETTING


def test_the_promotion_gate_reports_the_hourly_breakdown() -> None:
    """A gate given timestamps says whether the record is spread across hours.

    `node/breakdown.py` had **no caller in the package** until this: the audit
    on 2026-11-19 found 196 top-level names defined and never referenced
    outside their own file, and this module's own docstring calls its hourly
    cut "one of the two gates worth most". A gate nobody can invoke is not a
    gate.

    Reported and not decisive, deliberately - a third statistic with a third
    threshold gives an effective trial count nobody can compute, which is the
    argument `statistics.register` makes for keeping exactly one deciding gate.
    """
    from till_infinity.node.evaluate.promotion import Gate

    hour = 3600.0
    # Twenty-four returns, one an hour: spread across the clock, and
    # deliberately inside a single day so the day-block arm has to decline
    # rather than raise - `verdict` is read on a live path.
    even = Gate(
        name="even",
        criterion="beats its twin",
        control="day-shuffled twin",
        candidates=3,
        episodes=24,
        passed=True,
        returns=tuple(0.01 if i % 2 else -0.004 for i in range(24)),
        stamps=tuple(i * hour for i in range(24)),
    )
    spread = even.by_hour()
    assert spread is not None, "timestamps were supplied, so the cut must run"
    assert isinstance(spread[0], bool)
    assert spread[1]
    assert "by hour:" in even.verdict()[1]
    assert even.day_block() is None, "one day cannot be day-block resampled"
    assert "day-block" not in even.verdict()[1]


def test_the_gate_stays_silent_about_hours_it_was_not_given() -> None:
    """No timestamps, no breakdown, and no pretence of one.

    The same bargain `deflated` strikes with `trial_sharpes`: a statistic that
    needs context a caller did not supply reports nothing rather than reporting
    a number computed from a default. `absent is not zero` is the standing rule.
    """
    from till_infinity.node.evaluate.promotion import Gate

    bare = Gate(
        name="bare",
        criterion="beats its twin",
        control="day-shuffled twin",
        candidates=3,
        episodes=24,
        passed=True,
        returns=tuple(0.01 if i % 2 else -0.004 for i in range(24)),
    )
    assert bare.by_hour() is None
    assert "by hour:" not in bare.verdict()[1]


def test_a_contained_exception_is_recorded_not_only_logged() -> None:
    """**The defect this closes, and the regression that reopened it.**

    On 2026-11-19 a live desk reported `(bug):on_data` on 2 of 4 fires. The
    guard counted every occurrence and logged the first with its traceback - to
    the container log, which the recreate that shipped the OMS fix destroyed.
    A bug had been seen, counted, and made undiagnosable by a routine deploy.

    The guard retired with the desk that held it, and **the framework is not a
    replacement**: `Actor.handle_bar` logs the exception and re-raises, which
    was measured on a backtest as a rule seeing one bar of five and `run()`
    propagating. So the failure got worse rather than quieter - one rule's bug
    takes the node with it.

    `_record.guarded` is the containment and `_record.bug` is the durable
    record. The `notes` table is a bind mount that outlives the container, and
    `record.notes(kind="bug")` reads it back.
    """
    import inspect

    from till_infinity.strategies import _record

    guard = inspect.getsource(_record.guarded)
    assert "bug(self, exc, where=" in guard, (
        "guarded() swallows the exception without recording it, so a recreate "
        "deletes the only record of a contained exception"
    )
    body = inspect.getsource(_record.bug)
    # The rationale carries the traceback, because that is the field a person
    # reads back and the whole point of the note.
    assert "traceback.format_exception" in body
    assert '"rationale"' in body
    assert '"kind": "bug"' in body
    # And recording a bug must not be able to cause one.
    assert "contextlib.suppress" in body


def test_every_rule_guards_the_handler_its_data_arrives_on() -> None:
    """A guard on seven of eight rules is the eighth rule killing the node.

    Checked against the registry rather than a list here, so a rule added
    without a guard fails this instead of being quietly unprotected.
    """
    import ast as _ast
    import inspect

    from till_infinity.strategies._leaves import LEAVES

    assert LEAVES, "an empty registry would pass this vacuously"
    handlers = {"on_bar", "on_order_book_deltas", "on_quote_tick", "on_data"}
    unguarded: list[str] = []
    for leaf in LEAVES:
        tree = _ast.parse(inspect.getsource(inspect.getmodule(leaf.strategy)))
        for cls in tree.body:
            if not isinstance(cls, _ast.ClassDef) or cls.name != leaf.strategy.__name__:
                continue
            for fn in cls.body:
                if not isinstance(fn, _ast.FunctionDef) or fn.name not in handlers:
                    continue
                if not any(
                    isinstance(d, _ast.Name) and d.id == "guarded" for d in fn.decorator_list
                ):
                    unguarded.append(f"{leaf.rule}.{fn.name}")
    assert not unguarded, (
        f"{unguarded} would propagate out of the handler. `Actor.handle_bar` "
        "re-raises, so the engine stops rather than the rule stopping."
    )


def test_the_gate_reports_pbo_when_given_the_trials_series() -> None:
    """PBO answers what the deflated Sharpe cannot: did the winner keep winning.

    `node/selection.py` had **no importer in the package** before this. Its own
    docstring says `metrics.py` answers "is this Sharpe real given the sample"
    and it answers "is this Sharpe real given that it was *picked*" - and
    `statistics.register` cites candidates that "passed DSR, PBO and SPA" while
    nothing here could compute a PBO at all.

    The fixture is the honest case for it: twenty trials of pure noise, one of
    which wins in sample by luck. A high PBO is the correct reading.
    """
    import random

    from till_infinity.node.evaluate.promotion import Gate

    rng = random.Random(11)
    trials = tuple(tuple(rng.gauss(0.0, 0.02) for _ in range(120)) for _ in range(20))
    gate = Gate(
        name="noise",
        criterion="beats its twin",
        control="day-shuffled twin",
        candidates=len(trials),
        episodes=120,
        passed=True,
        returns=trials[0],
        trial_returns=trials,
    )
    pbo = gate.overfitting()
    assert pbo is not None, "the trials' series were supplied, so PBO must compute"
    assert 0.0 <= pbo <= 1.0
    assert "PBO" in gate.verdict()[1]
    # Without them it says nothing rather than computing from a default.
    bare = Gate(
        name="bare",
        criterion="beats its twin",
        control="day-shuffled twin",
        candidates=20,
        episodes=120,
        passed=True,
        returns=trials[0],
    )
    assert bare.overfitting() is None
    assert "PBO" not in bare.verdict()[1]


def test_the_gate_reports_a_day_block_interval_across_enough_days() -> None:
    """Whole days resampled, because an i.i.d. interval here is far too narrow.

    Trades cluster in days and regime labels persist for hours, so resampling
    rows assumes away the dependence that matters. `node/stability.py` had no
    importer before this either.
    """
    from till_infinity.node.evaluate.promotion import Gate

    day = 86_400.0
    gate = Gate(
        name="spread",
        criterion="beats its twin",
        control="day-shuffled twin",
        candidates=3,
        episodes=40,
        passed=True,
        returns=tuple(0.01 if i % 3 else -0.012 for i in range(40)),
        stamps=tuple(day * (i // 2) for i in range(40)),
    )
    band = gate.day_block()
    assert band is not None, "twenty distinct days is enough to resample"
    assert band[0] <= band[1]
    assert "day-block" in gate.verdict()[1]
