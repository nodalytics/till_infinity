---
name: finding-edges
description: Use when hunting for a trading edge, proposing a gate or filter, or tuning the structures and trading models in this repo - the null-first method that has refuted two dozen ideas here, and the checks that catch the mistakes this desk actually makes
---

# Finding an edge, and improving the models

**Default to light (operator, 2026-12-27).** Test a thesis with a plain backtest - trades,
win rate, return, drawdown, equity curve, per instrument - and write a short doc. The nulls,
twins, trial counts and deflation below are the reference for when the operator asks for
them, not a gate every idea must pass. Look-ahead, fill prices and real costs still apply.

This desk has measured a great many ideas and refuted nearly all of them. That
is not pessimism, it is the base rate, and the method below exists because
every shortcut around it has produced a confident wrong answer in this
repository's own history.

**Read [research/docs/findings.md](../../../research/docs/findings.md) and
[walks-and-edge.md](../../../research/docs/walks-and-edge.md) before designing
anything.** Findings is the synthesis; walks-and-edge is what the null means.
The short version: this desk can forecast risk and cannot yet forecast
direction.

## Before you measure: has it already been refuted?

[research/docs/README.md](../../../research/docs/README.md) is an index of questions and answers, each marked
**measured** or **planned**. Grep it before designing. The ideas below are
settled; proposing them again costs a day each.

| idea | where | the answer |
|---|---|---|
| a rolling quantile of `edge` | [docs/edge.md](../../../docs/edge.md) | worse than the constant passing the same volume, 10,483 pairs |
| levels attract price | [docs/magnet.md](../../../docs/magnet.md) | 44.9% reached against 49.5% for an arbitrary price the same distance away |
| a reward-to-risk **gate** | `trading/risk.py`, at the `reward_to_risk` gate | 0.908R ungated against 0.868R at 1.2, refusing 40,421 of 47,676 calls |
| BOS/CHoCH as a better level | [lrc-retest.md](../../../research/docs/lrc-retest.md) | every broken level holds 0.601, BOS or not |
| the LRC break-and-retest setup | [lrc-retest.md](../../../research/docs/lrc-retest.md) | −0.291R over 167,501 trades, walks −0.274 |
| a structural take-profit | [structural-target.md](../../../research/docs/structural-target.md) | reaches 1/(1+D) no more often than a walk, 1,928,819 trades |
| pausing a strategy on recent P&L | [strategy-switching.md](../../../research/docs/strategy-switching.md) | no better than pausing at random |
| Boom/Crash spikes following the trend | [structural-target.md](../../../research/docs/structural-target.md) | rate and size flat across every 1h/4h/1d bucket |

A refuted idea can be re-opened, but only by changing the *claim*, not the
hope. "BOS retests, but trend-aligned and with a strong displacement" is a
different claim; "BOS retests, but tuned harder" is not.

### Name the claim a refutation closed, not the family it was in

The table above is a list of **claims**, and it is read wrongly if it is taken
as a list of forbidden subjects. Levels have now been measured six ways and
every one is null, which makes it tempting to write "levels are closed" and
stop. That sentence is not what was measured, and acting on it would retire the
only state description this desk has.

**Price is the summary of the information. Whatever we trade, we trade the
geometry of price**, so "the geometry is null" cannot be a finding - it is a
statement that no observable exists. What the six studies closed is narrower
and worth keeping straight:

| the claim that was closed | where | what it does **not** close |
|---|---|---|
| a level **attracts** price | [magnet.md](../../../research/docs/magnet.md) | that a level is a price many participants compute |
| a level **blocks** price in the path | [level-shield.md](../../../research/docs/level-shield.md) | the exit side at a different horizon or unit |
| a level is **graded** by how it behaved before | [gap-levels.md](../../../research/docs/gap-levels.md) | grading it by who is watching it |
| topology finds levels a ruler had not | [topology.md](../../../research/docs/topology.md) | that the ruler's levels describe the state |
| the new extreme after a trap | [trap-levels.md](../../../research/docs/trap-levels.md) | the midpoint, which read better |
| a level's own **record** predicts | `level-signatures.md` | `abs(record - 0.5)`, which read 0.6006 against 0.5005 |

That last row is the pattern to copy. The raw record was null and the *distance
from indifference* was not, and nobody would have found it by asking whether
levels work; they found it by asking which function of the level is the
observable.

**So the live reformulation of a magnet is watchedness, not attraction.**
Liquidity rests where many participants compute the same price, which is a
claim about agreement rather than about force, and it is tested with the
**time exponent** rather than the return rate - a return rate is geometry and
is matched by a distance-matched placebo on every class. Nothing in the table
above tests agreement, so it is open.

Two rules keep a reopening honest:

1. **Write the new claim as a sentence that the old study could not have
   tested**, and say which row above it is distinct from. If you cannot, it is
   the same claim.
2. **Keep the refuted version as an arm in the new run.** If the reframed
   statistic beats its null and the old one does not, that is the evidence the
   reframing was real; if both beat it, the reframing added nothing and the
   finding belongs to the old claim.

## The null comes first

Write down what the null produces **before** looking at the result. For a trade
rule the null is two things, and you need both:

1. **1/(1+N)** - on a driftless walk the chance of reaching +N R before −1R is
   exactly 1/(N+1), so every reward-to-risk has expected value zero. R:R alone
   cannot make money. Beating 1/(N+1) is the entire game.
2. **Matched random walks** - iid and GARCH, same volatility, same calendar,
   same costs. Markets are close to walks, so most patterns *should* look
   similar on both. Matching them does not make the pattern fake; it means
   trading it this way has no edge.

Say "matches the walks: no edge before costs". Do not say "artefact" - that word
is reserved for measurement bugs (look-ahead, fill errors, cost scaling).

**Lead with the tail.** Real P(≥ N R) minus the walk's, at the N the trade is
built for. An edge that fires twice a month and reaches 10R 15% of the time
against 9% on walks is a real edge.

## The controls that have each caught a wrong answer here

**Duty cycle, for any on/off or sizing rule.** On a losing book *any* rule that
trades less shows a profit improvement. Report net **per unit traded**, and
compare against randomly switching off at the same rate. Every pause rule tested
on this desk beat the baseline by hundreds and none beat its own random twin
(p ≈ 0.45-0.51).

**Multiplicity, for any search over cells.** Count the cells you looked at -
instruments, timeframes, parameters, strategies - and apply Benjamini-Hochberg.
Picking the best of 43 instruments gives a winner every time. On this desk 18 of
43 instruments were nominally profitable where chance gives 22, and **not one
survived BH as profitable** while five survived as losers.

**A discovery / confirmation split.** Fix a date, find on one side, confirm on
the other. A tail picked out of many cells looks good by chance.

**But a split that disagrees is not automatically a refutation.** The operator's
standing instruction, 2026-11-07: *"for the regime check I think it is necessary
but not important, given strategies and findings are meant to be regime specific
sometimes - it might not work across regimes every time."* Demanding that an
edge hold in every period rejects things that work for understandable reasons,
and a mechanism that only operates in one regime is still a mechanism.

So run the split, and report it as **information rather than as a verdict**. The
question a disagreement raises is not "is this real" but **"which half are we in
now, and is there something observable that says so"** - which turns a pass/fail
into a gating condition, and a gating condition is more useful than a rejection.
What is *not* acceptable is deploying across a disagreement without naming it:
a rule that pays in one regime and loses in the other, run blind, is a bet on
the regime and not on the edge, and it should be sized as one.

**The microscope, before any verdict.** A pooled mean hides its parts, and the
operator's standing instruction is to break every result down - by instrument,
by what triggered it, by shape, by session, by how long the setup took. Two
things come out of this reliably: a pooled number that inverts in its subgroups
(a level rule read -0.144 pooled, +0.335 and -0.292 on its two triggers), and a
cut that turns out to be a property of the measurement rather than the market
(that same split was mostly band *width*: 207 of 271 entries were "sweeps" at a
narrow band and 10 of 963 at a wide one).

**Ask what differentiates, not only whether it works.** A rule that is flat
overall can still have a reading that separates its own outcomes. Volatility is
the first thing everyone reaches for and is usually the wrong lens - measured
around one level sequence, ATR *rises* into the setup and separates winners
from losers by 0.02 of its own median. The approach (how far price travelled to
arrive), the level's age, its distance to a round number, and where it sits in
the range are all cheap to record and one of them confirmed out of sample where
the rule itself did not.

**What a null decides, and what it does not.** A null cannot tell you an effect
is absent, and a result on shuffled or placebo data does not by itself veto a
decision - the data and the movements are different, which is the operator's
own objection and it is correct. What a null does is **attribute**: it runs the
same detector with exactly one property removed, so whatever survives belonged
to the selection and not to the thing. Name the property in the arm's label.
Each branch changes what gets built:

- the effect survives the shuffle -> it is the selection, so keep the selection
  and drop the apparatus around it, which is a cheaper rule;
- a distance-matched placebo takes most of it -> the geometry is doing the
  work and the structure is decorative;
- both arms go flat and the real one holds -> the structure is earning its
  keep and is worth building properly.

**Block bootstrap when the rows are not independent.** Regime labels persist for
hours and trades cluster in days, so an ordinary standard error is far too
narrow. Resample whole days.

**Check the attribution before trusting any grouped table.** `DEFAULT_MAGIC` is
777701 and `magic_for` is `base + 1 + MAGIC_ORDER.index(name)`, so reading a
magic against the wrong base relabels *every* strategy as its neighbour - and
every neighbour is a real strategy name, so the table still reads as a finding.
Use `strategy_for(DEFAULT_MAGIC, magic)`, never hand arithmetic, and cross-check
against the MT5 order comment, which carries `till <strategy>`.

## Costs, and what a target can and cannot change

Cost in R is `cost_px / risk` - **set by the stop, not the target**. Moving a
target further out does not dilute the spread by a single basis point; it only
reshapes a zero-mean distribution. A setup losing 0.29R a trade on a 0.78-ATR
stop is paying for the stop, and no exit rule fixes that.

So when a rule loses, separate the three causes before proposing a fix:

- **no edge** - P(N R) sits on 1/(1+N). Nothing but a different signal helps.
- **cost** - the stop is tight relative to the spread. A wider stop, fewer
  trades, or a cheaper instrument.
- **geometry** - reward below risk for arithmetic reasons. This one is fixable
  and worth fixing: see `Strategy.reward_floor`, which moves a target out and
  refuses nothing.

## Race labels, and six ways the accounting lies

Most labels on this desk are races: did price reach A before B, inside N bars.
Every one of the following was found in a **single day** of measuring one
detector, 2026-11-17, and each on its own moved a headline by more than any
real effect this desk has ever found. Read them as a checklist against any
harness that scores a barrier.

1. **The label's own arithmetic belongs in the incumbent.** "Price reaches `k`
   ATR from the origin" is already partly satisfied at the decision bar,
   because price has travelled from the origin to that bar's close. That
   cushion is known with no information about the future, so anything
   correlated with it - bar size, wick length, where in its range it closed -
   reads as skill. Candle geometry showed a **+0.15 AUC lift** over a
   volatility-only incumbent; with the cushion in the incumbent, the incumbent
   went 0.5391 to **0.7467** and the lift turned negative at a day-block 90% of
   `[-0.0381, -0.0057]`. Write the arithmetic down **before** fitting, and put
   every term of it in the baseline.
2. **A timeout is not a stop.** Scoring an unresolved race as a full loss read
   **-0.3440R** a trade where marking out at the window's close reads
   **+0.0309R**. Only **1.6%** of rows timed out - but they averaged
   **+2.04R**, because a race that is still alive after a long time in a wide
   geometry is usually alive and winning. A 1.6% misclassification moved the
   answer by 0.37R and reversed its sign.
3. **A barrier placed beyond a barrier that already breaks the loop is
   unreachable.** A padded stop sat a quarter-ATR below an origin that the loop
   `break`s at, so the padded arm was a **bit-identical copy** of the unpadded
   one. A control that is secretly the treatment reads as perfect agreement,
   which is the most reassuring possible output. Assert that two arms differ on
   at least one row.
4. **An entry can be already past its own stop.** Entering at the close of the
   bar that touches a level puts **22%** of entries (109 of 494) beyond a stop
   a quarter-ATR behind that level. Scoring them divides a three-ATR reward by a
   near-zero risk, and one row then carries an instrument. Count them and drop
   them; a position that was never openable is not a loss either.
5. **A label normalised by current volatility is predicted by volatility mean
   reversion.** "No bar in the next sixteen is under half an ATR" is easier when
   the ATR is low, so the ATR quantile reads **AUC 0.36** on it - a strong
   *inverse* signal that is pure definition. `strata_auc` in
   `research/ideas/persistence.py` is the fix: compute inside volatility
   strata, where the same feature reads 0.47.

6. **Score the label you fitted.** A planted-effect power sweep fitted its
   models on the planted label and then computed the headline interval against
   the **real** one. At a plant governing 20% of rows the per-set AUCs read
   `base` 0.7008 and `full` 0.7466 while the interval beside them printed
   `[-0.0481, -0.0258]` - the right sign for a model being graded on a
   different exam. It is invisible at plant 0, where the two labels are the
   same array, so every published figure was unaffected and the *power curve*
   was wrong in the direction that makes a null look safer. Build the
   evaluation label once, outside the loop, and pass that one everywhere.

   The same sweep had a second fault worth naming: the planted direction was
   drawn over the **whole** feature set, which includes every baseline column,
   so a planted effect lifted both arms together and the difference under test
   stayed flat at every strength. **Plant on the columns the baseline cannot
   see**, or the curve measures a claim nobody made.

The common shape: **every one of these makes the harness look better or worse
than the market, and none of them is a coding error.** They are design faults
in the mapping from a trade to a number, so no test suite catches them. What
catches them is reading the accounting out loud - what is the entry, what is
the risk, what happens if nothing resolves, what does the control actually
differ in - before believing any mean.

## The window is 7 days, 3 months or 1 year - and one of them cannot be verified

The operator's definition: **short is the last 7 days, medium the last 3
months, and 1 year is the maximum useful lookback.** Older than that is a
different regime rather than more data, because the premise is an adapting
process and not a durable rule.

**So say which window a number came from, and state the arithmetic on a 7-day
one.** At about a dozen trades a day the desk makes **~84 in a week** against
the **350 to 800** `projecting.Trade.trials` needs before a win rate can be
told from its geometric baseline. A 7-day edge can be **acted on and never
verified**; 3 months is the shortest window that can be. "It worked last week"
is a statement about 84 trades and has to be labelled as one.

### An edge cannot be detected as stopping inside the window in which it stopped

This is the constraint that governs every adaptive design here. Detecting a
*change* in a win rate - telling A from B rather than A from its baseline -
needs roughly two to four times the sample, so **1,500 to 3,000 trades**, which
at this desk's rate is **18 to 36 weeks**.

Two measurements say the same thing from other directions:

* `research/docs/edge-life.md`: the decay estimator is **blind**. Planted
  half-lives of 10, 50, 200, 1,000 and **infinity** all return **3.5 to 4.6
  trades**.
* `strategy-rotation-is-not-timeable`: **every pause rule tested matched random
  pausing at the same duty cycle.**

So a detector reading the edge's own P&L fires on noise. If you are asked to
build one, build one of these instead and say why:

1. **Condition on a state, not a score.** Log volatility reads `rho` 0.9963 to
   0.9995 with half-lives of 185 to 1,253 hours - readable now and still true
   in an hour.
2. **Run every rule and let the state set the sizes.** No switching decision,
   no detection latency.
3. **Detect breaks, not fades.** A venue fault or a gate refusing everything is
   **one event**; `venue-faults-hide-below-the-strategy` exists because a rule
   that never fires and one that *cannot* fire read identically.

**This is where the two halves of "not trading" sit.** A rule's stand-aside is
item 1, a readable state, and it is measured against a random rest at the same
duty cycle. A book's kill switch is mostly item 3, a break, plus a loss bound on
the book's P&L that is costed - duty cycle, left tail cut, expectancy given up -
and never read as detecting a fade. Either one unlogged or unmeasured does not
count; `AGENTS.md`, "Books have kill switches", has the layering.

## A cost in R is only comparable to its own volatility unit

Cost in R is `spread / stop distance`, so every cost number on this desk has a
volatility denominator hiding in it - and **the choice of denominator decides
marginal verdicts.**

Measured 2026-11-21, screening instruments against
`SurpriseProfile.cost_share` (a 10% gate on a 2R target over a 2-vol stop).
Eight ATR definitions were swept against the ten feeds already on record. Only
the **bar's own unsmoothed high-low range** reproduces them - audcad 2.94%
against a recorded 3.0%, nzdusd 8.33% against 8.6%.

**A Wilder(14) ATR puts nzdusd at 90% of bars inside the gate where the bar
range puts it at 62%.** The record rejects that feed; a smoothed ATR would have
admitted it. Smoothing averages quiet bars into loud ones, which flatters
precisely the instruments whose problem is a wide spread against a *typical*
bar.

So: **state the volatility unit with any cost figure**, and never compare a
cost computed one way against a band computed another. Re-running an admission
screen with a smoothed ATR would silently widen the book, and nothing in the
output would say so.

## Roles: a role is a distance, never a veto

`quant-research/research/prod/specs/2026-11-21-roles-design.md`
is the record. Two packages already compose roles -
`SurpriseEdge(Surprise, ManagedExit, EdgeEntry)` is decision, exit and entry;
statespace splits dispersion from price - and the open additions are `location`
and `reaction` from slower frames and a `gauge` from `projecting.py`.

Three rules when measuring one:

* **A conjunction multiplies its way out of existence.** `reactive-zones.md`
  ran confluence as a vote: **271 entries to 1 to 0**. Express a role as a
  **distance with a tolerance to sweep**, so a sample survives - measured
  2026-11-21, a 4h-to-15m zone tolerance goes from **7% retention at exact
  overlap to 65% at 0.5 ATR**.
* **Judge it marginally**, against the same rule without it, not against zero.
  `the-book-is-composable-judge-rules-marginally`.
* **A free ordering is a grid.** Four frames into three roles is 24
  assignments, so the real best is compared to **the shuffled best** -
  `rsi-ma-momentum.md` ran 414 cells whose 7-day leaders had 0 of the top 10
  positive the next month and whose shuffled market's best beat the real one's.

## Legs, turns and origins are in scope

The operator's standing instruction, 2026-11-17: *"anything that concerns
leg(s) analysis, we are in, the data we are using has to do with legs, so turn
points, etc are important to us."*

So read the turn kills narrowly. [turns-fast.md](../../../research/docs/turns-fast.md)
closed **a fixed-drop turn label on an hourly clock, carried by `vol` alone**,
and [turning-points.md](../../../research/docs/turning-points.md) closed **HH/HL
structure as a side**. Neither closes the leg as an object, and the leg
vocabulary - the origin, the push, the pull, the running extreme, the age - is
how this desk describes state. Build the objects; null the claims.

One discipline specific to them: **a leg definition that uses the forward path
is a labeller and not a signal.** The supplied pull-origin definition is four
clauses, and only the first two - a 15-bar pivot, a 1.5 ATR fall into it - hold
at the candle's close. Split any such definition at the point where it starts
reading the future, measure the candidate set as the universe, and make the
forward clauses the label.

## Publish, then measure, then gate - in that order

Every refuted gate in the table above was built before it was scored. The
ordering that works:

1. **Publish the reading as a feature** on every decision, named so it can be
   scored later (`regression_slope_vol`, `displacement_vol`). Costs nothing and
   gates nothing.
2. **Read the record** once there is one, against the nulls above.
3. **Gate only what survived**, as a separate change with its own measurement.

Two disciplines for step 1, both learned the hard way:

- **Absent is not zero.** A dict of zeros written on every decision reads, later,
  as a measurement. Return `{}` and omit the key.
- **One column, one unit.** A feature that silently falls back to a different
  scale (ATR when the volatility unit is missing) puts one journal column in two
  units, and both readings look fine. Publish nothing instead.
- **Carry the sign.** `efficiency` went in unsigned and the repo's own note says
  the obvious way to trade it would have had the sign backwards.

## Judging what the desk actually did

**The broker's deal history is the only complete record.** The journal is
authoritative for *intent* - strategy, gates, `reward_to_risk` - and undercounts
outcomes: positions open across a restart come back without `risk_money`, and
decisions age out before outcomes do. Pull deals from inside the container
(`GET /api/v1/history/deals?days=N`), net `profit + swap + commission + fee` per
`position_id`. The endpoint retains about 26 days whatever you ask for, so two
pulls are over different windows.

Report P&L, win rate, profit factor, max drawdown **and** a permutation test:
shuffle the same trades into random order and see whether the real drawdown is
deeper than its own shuffles. Near 0.50 means the depth is variance and position
sizing, not a losing run - which is the case for most of this desk's
instruments, where the drift is tiny against a per-trade sd and sizes vary 10-25x.

## When the fix is to the measurement, not the model

Most of the work here is measuring, and a measurement can be wrong in a way
that looks like a result. The defence is to decide **in advance what the fixed
estimator must do**, so a better-looking number cannot be mistaken for a
correct one.

**State the criterion before the fix.** Measuring the roughness of volatility,
the criterion was that the exponent *stops moving* when the estimation window
changes - because the roughness of volatility is not a function of how finely it
was measured. The correction raised every number into the range the literature
reports, which was tempting and not sufficient: the exponent still drifted by a
factor of three across windows, so no value was quoted and nothing was built on
one. A number in the expected range is the weakest possible evidence, since
that is what a bug tuned until it looked right also produces.

**Weight a control by what it shares with the market, and take the ordering
rather than the number.** A simple generator reproduces almost none of what
makes a real series hard - markets run kurtosis 47-74, absolute-return
autocorrelation 0.21, and wickier bars than any of them. So a favourable
synthetic gives a rough idea of how things may go and little more. Measured
2026-12-12 on the reversion rules: on a pure OU path the impulse filter beat
the baseline which beat re-entry, and that ranking held on a path with
volatility bursts - but every arm there returned +0.2 to +0.4R at t over 15,
because OU is mean reversion made into data and the rule is checking arithmetic
rather than earning. **Discount the size and the t almost entirely.** The same
control's real value was isolating a mechanism: the filter gained as much with
no bursts present at all, which is how we know it selects shallow deviations
instead of avoiding impulses, and that changed what the option is called. A
control that changes an interpretation has earned its keep; one that produces a
large number has not.

**Keep a control that must read nothing.** The Deriv synthetics are generated
with constant volatility, so there is no rough-volatility process in them and
the honest answer is "undefined, all noise". They came back 0.008-0.026 at
89-96% noise while FX read 0.04-0.18. An estimator manufacturing a result out
of estimation error would have given them the same answer as the real markets.
A control that **must** come back empty catches what a control that should come
back smaller does not.

**Expect the correction to be the size of the effect.** A third to a half of
what the naive estimator read on FX was estimation error. When a correction is
that large, the uncorrected version of every nearby measurement is suspect too,
and that is a reason to go back through them rather than to publish the one.

### A zero is a reading, and a reading can be of nothing

Three defects found in one session, each of which turned a working rule into
`+0.00 over 0 positions`. None raised, none logged, and all three read as *the
strategy declined to trade*.

* **`BacktestNode` disposes the engine before it counts.** `_run` calls
  `engine.dispose()` - "drop data and all state" - then `engine.get_result()`,
  whose `total_orders` is `cache.orders_total_count()`. It counts an emptied
  cache, so every run reports 0 orders and 0 positions whatever it did, while
  `stats_pnls` comes off the portfolio analyzer and survives. One result read
  `PnL (total): -62.32` at a 0.25 win rate **next to `total_orders = 0`**. Set
  `dispose_on_completion=False`.
* **A producer scoped to an interval the data does not hold.** The statespace
  engine folded `('1m', '5m')`; the catalogue holds nothing but 15-minute bars.
  `Settings.wants` returned False and `observe_bar` returned `None` on all
  5,135 bars - and that return also covers "unwarmed" and "no variance", so
  there was nothing to see.
* **Persisted progress leaking into a replay.** The actor restored its fold
  state on start and refuses a bar at or before the last one folded. Cell one
  of a sweep placed 18 orders; cell two over identical data placed 0.

The rules that fall out of this:

- **A count of zero beside a non-zero P&L is a reporting bug, never a null.**
  Read the two together on every cell and treat disagreement as a defect in
  the harness.
- **Before reading a zero as a decline, prove the chain was exercised.** Count
  the producer's own returns - bars in, readouts out, proposals out, orders out
  - and find the stage where the number dies. Four counters over one run
  located all three of these.
- **A silent `None` that means four things will eventually mean the wrong
  one.** Where one return value covers "out of scope", "unwarmed" and "no
  variance", a scope bug is indistinguishable from a warmup. Count the branches
  separately even if you log none of them.
- **Reproduce a cell twice in one process.** Any sweep whose cells share state
  will pass its first cell and silently zero the rest; two identical runs that
  disagree is the cheapest possible test for it.

## Reading outside finance, which is where most of this year's ideas came from

A standing part of the work, not an aside. The best structural ideas this desk
has adopted came from papers with no financial content at all, and the pattern
in which ones transferred is consistent enough to use as a filter.

**What to read.** Physics, mathematics, biology, chemistry, numerical
analysis, machine learning - anything where people model a **latent state
observed through noise**, which is most of science. The search terms that
work are the package's own vocabulary rather than the market's: state-space,
filtering, long memory, changepoint, surrogate model, identifiability,
structure-preserving discretisation, spectrum, observability.

**What has actually transferred**, as evidence rather than encouragement:

* A **chromatography** paper on predicting retention times across
  laboratories gave the rank-then-map architecture - predict the *order*, map
  the order to the value with a handful of anchors - because retention times
  do not transfer between instruments and retention order does. That is the
  portability problem exactly, and this desk had the result in miniature
  (AUC 0.5005 for a level's raw record against 0.6006 for `|record - 0.5|`)
  and had not generalised it.
* **Two fluid-dynamics papers** independently said to handle a discontinuity
  by widening rather than cutting. Measured here, that **lost** to resetting
  by an order of magnitude - and the reason it lost was the useful part: a
  shock in a conservation law is a *localised* failure of a valid model, and
  the member in question was losing 68 nats a bar continuously.
* An **echo-state-network** paper said poles and memory horizons are how you
  understand a nonlinear state-space model. Applied, it found one member whose
  every mode is under forty minutes - so it structurally cannot represent a
  daily horizon, which no likelihood would have said.
* A **market-microstructure review** supplied the `H0 ~ 3/4` that a roughness
  harness here had been predicting from without a source.

**What has not transferred**, which is the more useful half. A lattice-Boltzmann
paper, a nanofluid surrogate paper and a hardware reservoir paper yielded one
corroboration each and no mechanism. The tell is reliable: a paper transfers
when it is about **the shape of an inference problem** - what is latent, what
is observed, what is identifiable, what the spectrum is - and does not when it
is about the *substance* of its own domain, however sophisticated.

**Three rules that keep this honest.**

1. **Write the null before the idea.** Every entry in
   `research/docs/statespace-from-papers.md` carries the null it would need
   here, written when the paper was read rather than when the measurement was
   designed. An idea without one is how a reading list becomes a backlog.
2. **Say what you did not read.** Summarising a paywalled paper from its
   abstract is fine; implying you read it is not. Two entries in that file say
   so explicitly, and the file is more useful for it.
3. **A cross-domain result is still a cell in the multiple-comparison
   surface.** Borrowing from twelve papers and testing twelve ideas is twelve
   tests, and the one that works needs the same evidence as a cell in any
   other grid.

**And the ambition is legitimate.** A state-space model is a very general
object - most of applied science is filtering something - so the chance that
the right structure for a market already exists in another field is high. The
chance that it arrives ready to use is low, which is what the nulls are for.

## Where the work runs

**Never on the production instance.** It has two cores and a 2.6GB container
limit; research there OOM-killed the live desk three times. Analysis belongs on
the lab (`.secrets/lab.sh`, 64 cores), and the journal is read from the host
bind-mount `~/till-data`, never through `docker exec`.

`lab.sh run <script>` **syncs the repo first**, which overwrites anything pushed
by hand. Push files after the sync, or launch with `lab.sh exec`.

## Improving the structures models

The same method, with one extra question: the structures service exists to say
*whether* a level is worth trading, so every change to it has to be scored
against the trades it produced, not against its own internal metric. A
calibration that improves `probability` and does not move the record has
improved nothing that matters.

Check the alignment claim before assuming it: this desk's strategies were found
to violate the entry/context timeframe contract in 9 of 17 cases, and the
violating trades made *more* money (+0.69 against −1.36 a trade), confounded
with interval. A plausible-sounding misalignment is still a hypothesis.

## Writing it up

Every study becomes a `research/docs/*.md` with a verdict table at the top, the
rules as frozen, the data, the results, and a row in `research/docs/README.md`.
Include the result that killed it, the caveat that weakens it, and any bug the
tests caught on the way - a study that quietly dropped its own off-by-one is
worth less than one that reports it.
