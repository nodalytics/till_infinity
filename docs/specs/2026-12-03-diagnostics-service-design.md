# A diagnostics service: judge the desk on the broker

**Opened 2026-12-03**, on the operator's instruction: *"we need a diagnostics
service in production, so we can be able to easily record things like this."*

Status: **design only. Nothing is built.**

## Why, and it is one incident

For twenty-one days the desk moved its own stops into profit and took them
there, and nothing said so. `statespace-surprise` closed 99 round trips:
**97 on a stop, 2 on a target.** The two that reached their target averaged
**+98.86**; the ninety-seven taken by a stop averaged **-28.35**. Net
**-2,552**, a realised reward-to-risk of **0.52** against a bracket intending
**2.0**, and a mean of **-0.129R on a 51% win rate**.

**Fifty-five of the fifty-seven profitable trades closed on a stop.** A trade
that closes in profit on a stop-loss had its stop moved above entry, and
nothing in this process moved it - `manage.advance` only moves a stop when
`break_even_at` or `trail_vol` is set, and both are unset in production.

**Every internal signal was true and useless.** The journal recorded
`exit_source = venue` ninety times, which is correct: a stop fill *is* a venue
close. The desk logged no error. The only thing that could distinguish "took
its target" from "was taken by a stop somebody else moved" was the broker's
own deal **reason code**, which exists nowhere in this process.

`node/status.py` already records the lesson, from three deploys on 2026-10-09
that were "built, tagged, deployed, health-checked and reported up **while
running none of the code they claimed**":

> *"a probe that answers from inside the process is worthless - it proves a
> process is alive, which Docker already knew ... because every check read our
> own side of the wire."*

That is this service's founding constraint. **It reads what we cannot
otherwise see.**

## Goals

1. **Join the broker's record to the journal.** The broker holds the reason
   codes; the journal holds `risk_money`, the denominator of R. `position_id`
   joins them. Neither alone could have found this.
2. **One compact line per rule per period**: n, mean R, its standard error,
   the day-blocked t, realised reward-to-risk against intended, and exits
   split by reason.
3. **Book-level reads**: pairwise correlation between rules and the effective
   number of independent edges, `N_eff = N^2 / sum(rho)`. The portfolio
   instruction of 2026-12-01 asks for marginal judgement; this is the number
   that supplies it.
4. **Named invariants**, each one a defect that has actually happened here,
   that fire by name rather than requiring somebody to look.

## Non-goals

- **Not a health probe.** `node/status.py` is that, and answers a different
  question: is this process running the code it claims.
- **Not a trading decision.** It never refuses, closes, sizes or pauses
  anything. `strategy-rotation-is-not-timeable` measured every pause rule we
  tried matching random pausing at the same duty cycle, so a diagnostic that
  acts on recent performance would be the rule we already refuted.
- **Not a replacement for `strategies/report.py`.** It consumes that join
  rather than reimplementing it.
- Not a dashboard. The output is lines the log and the journal already carry.

## Anti-goals

Failure even if it ships and runs:

- **Adding to the noise.** The desk already emits roughly **8,000 warning
  lines a day** - thousands of "N of M position(s) have not quoted" plus
  per-minute margin reconciliation - and that volume is part of why three
  weeks passed. A diagnostic that logs per trade makes the problem it was
  built for worse.
- **Any work on the hot path.** ADR 0005 holds that the journal is the record
  and not the hot path, and `_recorded()`'s two sqlite reads were measured at
  **94.9 ms** on the event loop that also submits orders.
- **Holding the broker's API key.** ADR 0002 forbids an adapter importing the
  journal, and the same boundary applies in reverse: the venue read lives with
  the venue.
- **A number without its sample and SE.** The house rule, and the reason the
  -0.129R above is reported with t -1.79 and a day-blocked -1.33 rather than
  as a verdict.
- **A standalone P&L reported as a verdict**, which the 2026-12-01 instruction
  forbids.

## Constraints that bind this design

**The broker is the only source of a reason code.** MT5 deal reasons
distinguish SL, TP, client, expert and stop-out. Nothing in the Nautilus event
or our journal carries them.

**The journal is the only source of `risk_money`.** R is `profit / risk_money`
and the broker knows nothing of our sizing.

**The join loses trades, selectively.** `strategies/report.py` records
`risk_money` zeroing across restarts making **839 of 1,486 closed trades - 56%
of the record - invisible to every report**, and on 2026-11-22 nine positions
opened with zero outcomes written because the desk was not running when they
closed. The outcome recovery closes that gap; this service must **report the
share it still loses** rather than quietly averaging over what survived.

**Correlation needs overlap, and the current book has none.** A year of deals
holds 4,441 closed positions across twenty magics, but the rules ran in
different periods: the legacy rules cover weeks 36-44, `statespace-surprise`
only 47-49, `zones` only 47. So `N_eff` is not computable on the current book
yet, and the service must say "not computable" rather than return a number
from two weeks of overlap.

**Sample bars are already on record.** `report.ENOUGH` is 30 per cell; a win
rate needs 350-800 trades; the operator's windows are 7 days to act, 3 months
to judge, 1 year as the maximum lookback. And every variant tried counts
toward the deflation the 2026-12-03 instructions require.

**Magic attribution has a base case.** `DEFAULT_MAGIC` means "ours, but we
cannot say which rule", which is what a position opened before per-rule magics
carries. Those rows are attributable to the desk and not to a rule, and must
be counted separately rather than dropped or pooled.

## The invariants, each with the incident that earned it

| invariant | the incident |
| --- | --- |
| A position must not close **in profit by its stop** while no trail is configured | 55 of 57 winners, 21 days, -2,552 |
| Realised reward-to-risk must not sit materially below intended | 0.52 against 2.0 |
| A rule must not trade without a **magic slot** | two rules ran an hour; their trades are unattributable for good |
| A registered rule must not receive **nothing** | the consumer-with-no-producer shape has hidden one topic four times |
| A decision must acquire an **outcome** | 9 of 9 on 2026-11-22; 839 of 1,486 historically |

The first is being built now as a standalone check and becomes this service's
first invariant rather than a one-off.

## Approaches

**A - an in-process actor on a slow timer.** It asks the exec client over the
bus for deals since a watermark, joins them to the journal, and says one line.
Cheap, uses the bus pattern the outcome recovery already established
(`venue.recover` / `venue.closed`), and keeps the venue read with the venue.
Bounded by what it can do without blocking: the heavy book analysis does not
belong on a two-core box beside the desk.

**B - a separate service.** Its own container, its own schedule. No hot-path
risk at all, but it needs its own venue credentials and its own copy of the
join, which duplicates `report.py` and crosses the boundary A respects.

**C - an offline report run on the lab.** No production component. Answers the
book questions well - correlation, `N_eff`, the greedy step-up - and answers
the invariants too late, because nobody runs it on the day a stop starts
moving.

**Recommended: A for the invariants and the per-rule line, C for the book
analysis.** The two questions have different clocks. "Is something moving my
stops" has to be answered within a day by the running desk; "does this leg add
to the book's Sharpe" is a monthly question and belongs where the compute is.
B buys nothing A does not, at the cost of a second credential.

## Left to the builder

- The period. Slow enough to stay off the hot path, fast enough that an
  invariant violation is seen the same day.
- The threshold for "materially below intended" on realised reward-to-risk.
  It should be stated, not tuned until it fires.
- Whether the per-period rollup persists, or is only a log line. A rollup in
  the journal is readable later; a line is not.
- How the watermark survives a restart, given members warm by replay and
  nothing here may assume the engine's progress.
