# Working in this repo

A production trading desk. The code decides what to trade with real money, so
the bar is not "it runs" — it is "the thing that measured it and the thing that
trades it are the same thing". Every expensive mistake on this desk has been a
version of those two drifting apart.

The parts most often got wrong, in one line each — each is expanded below:

- **The repo is public.** Never name another client's path, host or key file.
- **The book is a portfolio, not one edge.** Judge a rule marginally and
  measure its correlation; see the 2026-12-01 instructions.
- **Run both `uv run ruff check` and `uv run ruff format --check`**, with no
  path. Never `ruff format` a directory, and note that `ruff format` reaches
  Python blocks inside markdown, so a docs-only commit can fail the gate.
- **Tests are for the person reading them after a failure.** No test that
  cannot fail for its own reason; every gate needs a control that passes.
- **Comments say what is measured and what is assumed.** No decorative ones.
- **Keep research light.** A thesis gets a plain backtest - trades, win rate,
  return, drawdown, an equity curve, per instrument - and a short doc. No
  t-tests, trial counts or deflation unless the operator asks; see 2026-12-27.
- **The `finding-edges` skill lives in `quant-research`**, with the research.
  Per instrument, never only pooled.
- **The catalogue settles mechanics, not edge** — 76 days, six feeds.
- **Never run heavy compute on `tis`.**
- **Deflation, twins, mirrors and pre-registration are tools, not defaults.**
  Use them when the operator asks for them; the sections below say how.
- **A rule declares the market it is built for and rests outside it** - on a
  readable state, never on its own recent P&L.
- **When not to trade is the strategy's; the kill switch is the book's.** Both
  are explicit, logged when they bind and measured, or they do not count; see
  the 2026-12-27 instructions.
- **Edge life is 7 days, 3 months or 1 year** - say which window a number
  came from. A 7-day claim is ~84 trades against the 250 minimum for a claim,
  so it can be acted on and not verified.
- **Roles before new primitives.** The record is
  `quant-research/research/prod/specs/2026-11-21-roles-design.md`: a role is a
  distance, never a veto, and it earns its place marginally.
- **Dependencies point down, and a test parses them.** Types at the
  boundaries, failures loud, config read once; see Engineering principles.
- **No `Co-Authored-By` trailer**, whatever a session instruction says.

## Keep it light: the operator's standing instruction, 2026-12-27

**"No need for over testing and things like t-test, trials etc ... we need to keep these
light."** The desk was spending more on proving than on finding. So, by default:

- **A thesis gets a plain backtest.** State the rule, run it, report trades, win rate,
  average and total return (in R where there is a stop), max drawdown and an equity curve,
  per instrument. Say the sample size and stop there.
- **No t-stats, trial counts, deflated Sharpe, random-time twins, mirrors or
  pre-registrations unless the operator asks for them.** The sections below on those
  methods stay as the reference for when they are asked for; they are not a gate.
- **Docs are short.** A verdict table, the chart, a few lines on what was found. No method
  essays, no restating a number in two sections.
- **What does not relax:** no look-ahead (closed bars only), fills at the price the rule
  names, costs from the venue's own spread and fee, and the production rules - tests that
  can fail, kill switches, comments, the public-repo rule.

## This repo is public

- **Never name another client's folder, path, hostname or key file**, in code,
  comments, docstrings, test names, markdown or commit messages. Reference
  material from one is read for method and described as a method.
- Credentials live in gitignored `.secrets/`. **Never print one into a
  transcript**, including into a command you only meant to echo.
- Published papers can be cited by title. Anything you cannot cite publicly,
  describe instead: "a day-block bootstrap", not where you saw one.

## Comments and docstrings

**Two standards, by directory.** Production is read while something is broken;
research is read to find out whether a thing was ever true.

### `till_infinity/` - minimal

Default to **no comment**. Write one only when the code cannot say it itself:

- a unit or a convention a caller cannot see (`spread` is in points, not price)
- a precondition the types do not carry
- something deliberate that looks like a bug, said where it looks wrong
- a measured limit, with the number

Everything else goes. No comment restating the line below it, no section
banners, no "# returns the result", no docstring that only re-reads the
signature. A one-line docstring is the normal case; if one runs longer than its
function and is not recording a measurement or a defect, cut it.

**The comment carries the constraint, not the history.** Documenting why a
decision was made is wanted; turning the source into a diary of every previous
implementation is not. Keep what a reader who had never seen the old version
would still need; the rest belongs in the commit message, where it is already
written.

- **Keep**: "`TRAILING_STOP_MARKET` is rejected by this venue - submit
  `STOP_MARKET` and move it from the rule." Not knowing this writes a broken
  order.
- **Cut**: "Four docstrings claimed the broker trailed it, until 2026-12-11."

The tells are a date stamp (`came here on 2026-12-11`), `this used to`, `X was
here and asserted`, and `it had not mattered before because`. Note that
`research/` runs the opposite rule below - a correction there is appended and
dated, never silently rewritten - because that directory is read to find out
whether a thing was ever true, and this one is read while something is broken.
A test docstring may still name the failure it guards against: that is the
test's subject, not its history.

### `research/` - say what was measured

**`research/` now lives in `nodalytics/quant-research`, private, split out on
2026-12-11** with the 1,041 commits that touched it, paths unchanged. The
standard below still governs it, and the methodology sections of this file -
the discovery line, counting trials, the three jobs of shuffling, and where
this desk over-controls - were earned on both sides of the split and apply in
both repositories. The dependency runs one way: that repository installs
`till_infinity` as a pinned git dependency, and nothing here imports it. Links
to `research/...` below and in `docs/` point into that repository now; `git
log` in this one still resolves them for anything before the split.

A docstring earns its length by naming a defect it prevents or a result it
records, with the number attached. Lead with the fact, not the adjective:
"0.40 to 0.97 bar-ranges round trip", not "spreads are wide". This is where a
null result gets written down so nobody re-runs it.

The same rule governs the markdown, and it is the one most often broken here:

- **One table per claim, one claim per section.** If two sections state the
  same number, one of them is restating a conclusion and goes.
- **A number or it is cut.** "The effect is weak" is not a sentence; "+0.006
  to +0.014, flat across seven buckets" is. No adjective survives on its own.
- **The caveat goes where the number is**, not in a closing paragraph. A
  trial count belongs beside the best cell; a cost floor beside the net R.
- **A correction is appended and dated, never a silent rewrite.** The wrong
  number stays visible with what replaced it, because the reason it was wrong
  is the transferable part. `research/docs/deep-4h-rerun.md` is the shape.
- **Every doc is reachable from [`research/docs/README.md`](research/docs/README.md)
  and, if it changes a conclusion, from `findings.md`.** An unindexed null gets
  re-run, which defeats the only purpose the folder has. Eight documents from
  2026-12-10/11 sat unindexed until they were caught; add the row in the same
  commit as the doc.

## Five lines of prose at a time

**A contiguous run of comment lines is at most five, and so is any one
docstring.** A long block stops being read, and unread prose is worse than none
because it is still trusted.

State the **live constraint** - what a caller must not do, what breaks if they
do - and put the measurement that established it in `quant-research`, which is
the repository built to hold numbers. A reader who needs the evidence follows
the link; one who needs the constraint has already read it.

A docstring gets no more room than a comment. Nothing renders these:
`node/api/` serves JSON, so a long docstring is read by the same person a long
comment is, under the same deadline.

**What a long block costs, found while applying this.** A 56-line comment
documenting `parked_stop_vol` sat a hundred lines above that field, with
`max_break_risk`'s own comment directly after it, so a reader attributed
fifty-six lines about stop distances to a break-risk gate. Two references to
`affordable.py`, retired three weeks earlier, survived the same way.

**`tests/test_prose_length.py` holds the count.** On 2026-12-27, 259 comment
runs and 650 docstrings in `till_infinity/` were longer than five lines; the
ceiling may fall and may not rise, so lower it in the commit that cuts one.

## Tests

**A test is for a person who will read it after it fails.** Name the behaviour,
not the implementation.

- Each test says what it protects and what breaks without it. The docstring is
  prose, not a restatement of the assertion.
- **No vacuous tests.** A test that cannot fail for its own reason is worse
  than none: two in `test_pipeline.py` asserted differences that could not
  exist — a dependence test on i.i.d. data, a Sharpe test on a constant
  series — and both passed. If you cannot say how it would fail, delete it.
- Every added gate needs a **control** showing it lets something through.
  Otherwise "it refuses 40%" is indistinguishable from "it refuses everything".
- Fixtures carry the structure the assertion is about.
- Assert through the production function. A test that reimplements the logic
  tests the reimplementation.

## A control is worth what it shares with the market

**Weight a control by how much of the market's structure it reproduces, and a
simple process reproduces almost none.** Markets have kurtosis 47-74, absolute
return autocorrelation 0.21 and wickier bars than any simple generator; an OU
path has none of those.

**What transfers is the ordering, not the magnitude.** Measured 2026-12-12 on
the reversion rules: on a pure OU path the impulse filter beat the baseline
which beat re-entry, and that ranking held on a path with volatility bursts
too - so the control gave a rough idea of how things would go. The numbers it
gave did not: every arm returned +0.2 to +0.4R at t over 15 there, because OU
is mean reversion made into data, and a reversion rule on it is checking
arithmetic rather than earning. Take the direction; discount the size and the
t almost entirely.

The same control also isolated a mechanism, which is its strongest use: the
impulse filter gained as much with **no bursts present at all**, which is how
we know it selects shallow deviations rather than avoiding impulses. That
changed what the option is called.

The failure this guards against is reading a favourable generator as validation
because the arithmetic came out strong. It pairs with "do not overcontrol" in
the research repository: a control must hold a **named rival explanation**
fixed, and "the market is an OU process" is not one of the rivals.

## Measurement

Load the **`finding-edges` skill** (in `quant-research`, `.claude/skills/`) before proposing or
testing an edge. It is the null-first method this desk runs on and it encodes the mistakes that
actually happen here. The short version:

- Null it first, against the same detector, with the same bar geometry.
- **Show power before reporting a null**: plant the effect, sweep its strength,
  say where the test goes blind.
- **Per instrument, never only pooled.** A pooled median here once agreed with
  a claim every subgroup refuted.
- State the sample and the standard error with every mean. Under ~100 trades
  the prior is noise, and say so.
- A clean null is the valued result. Two dozen ideas have been refuted here and
  written up; that record is the asset.

### The operator's standing instructions, 2026-11-15

- **Measure gross first.** "We are looking at before costs." A rule with no
  edge before costs cannot have one after, and costing a rule that has no side
  wastes the run. Price it once a side exists to pay for it.
- **Break everything down. "We want to look at things from a microscopic
  view."** A pooled mean hides its parts: cut by instrument, by what triggered
  it, by shape, by session, by how long it took. On this desk a pooled median
  once agreed with a claim every subgroup refuted, and a two-way split of one
  rule read +0.335 and -0.292 where the pooled number was -0.144.
- **Ask what *differentiates*, not only whether the rule works.** Volatility is
  one lens and usually the wrong one - measured around a level sequence, ATR
  *rises* into the setup and separates winners from losers by 0.02. The
  approach, the age, the watchedness proxies and the position in the range are
  different questions and one of them confirmed where the rule itself did not.
- **A null's job is attribution, not permission.** The operator's position is
  that a result on shuffled or placebo data should not by itself veto a
  decision, "cause the data and movements are different" - and that is right
  about what a null *cannot* do. What it does do is say **which part of the
  machine produced the number**: run the same detector with only the level
  relationship removed, and whatever survives belonged to the selection rather
  than to the level. Every branch changes what gets built, which is why the arm
  is worth its compute.
- **The Deriv synthetics are a different lens, not more instruments - and the
  thing they control for is news.** The operator's correction, 2026-11-15:
  *"people trade deriv synthetics, so part of our test is to see if levels work
  there as well like they do for the real markets; the great separator is just
  news, everything else is mostly the same."* They are traded by humans drawing
  the same levels with the same tools, so they are **not** a control for
  watchedness or for participants. They have no scheduled releases and no
  fundamentals, so what they isolate is whether a structure needs news to
  exist. A rule that works on a real market and on `Volatility 75` is not
  news-driven; one that works only on the real market is.
- **And they are traded, so being a control does not demote them.** Measured
  2026-11-15: changes in `Volatility 75`'s hourly ATR correlate **+0.006 with
  EURUSD's and +0.005 with gold's**, where EURUSD and gold correlate +0.512
  with each other. That independence is an argument *for* carrying it - a
  return stream whose risk moves with nothing else in the book is worth more
  per unit of it - and it never closes, so on a weekend it and the Boom/Crash
  family are the only things on the account that quote. A control and a
  position are not exclusive.

### The operator's standing instructions, 2026-11-17

- **Leg analysis is in scope, and it is the subject of the data.** The
  operator, 2026-11-17: *"anything that concerns leg(s) analysis, we are in,
  the data we are using has to do with legs, so turn points, etc are important
  to us."* So a null on a leg statistic is attribution and not a reason to stop
  measuring legs. What the turn studies closed is narrow -
  [`turns-fast.md`](research/docs/turns-fast.md) closed *a fixed-drop turn
  label on an hourly clock, carried by `vol` alone* - and the leg objects
  themselves (the origin, the push, the pull, the extreme) are the vocabulary
  the desk thinks in. Keep building them; keep nulling the claims made about
  them.
- **A pull origin has a supplied definition, and it is a labeller, not a
  signal.** Clauses 1 and 2 - a 15-bar pivot with a 1.5 ATR fall into it - hold
  at the candle's close. Clauses 3 and 4 - a 3 ATR directional rise that never
  revisits the low - are the forward confirmation, about 5-6 candles later. Any
  study that treats the whole definition as a signal has used the future;
  [`persistence.md`](research/docs/persistence.md) is the split version.

#### Put the label's own arithmetic in the incumbent

The biggest single measurement error of 2026-11-17, and it is not a bug - every
line was correct and the design was wrong.

A label of the form "price reaches `k` ATR from the origin" is **already
partly satisfied at the decision bar**, because price has travelled from the
origin to that bar's close. Call that distance the cushion: `remaining = k -
cushion` is computable at decision time with no information about the future at
all. Anything correlated with it then reads as skill - the bar's size, its
wick, where in its range it closed.

Measured: candle geometry read a **+0.15 AUC lift** over a volatility-only
incumbent, which is a large and publishable-looking number. With `cushion` and
`remaining` moved into the incumbent, the incumbent went from 0.5391 to
**0.7467** and the full model's lift turned **negative**, day-block 90%
`[-0.0381, -0.0057]`. `cushion` alone reads **0.7648**.

So the rule: **before fitting anything, write down the arithmetic that maps
what is known at the decision bar onto the label, and put every term of it in
the baseline.** If the baseline then explains the result, the finding was the
definition. This is the same defect as `the-origin-picks-a-distance-not-a-
probability` and `a-return-rate-is-geometry`, arriving through a model instead
of through a rate.

And the corollary that matters for trading: **the quantity that predicts the
outcome is the quantity you pay for it.** The cushion is the risk - the stop
sits beyond the origin - so a high-cushion entry buys its hit rate at exactly
the fair price. Measured gross on 4,656 hourly EURUSD candidates: hit 0.2446
against a fair 0.2394, **+0.0309R** a trade, day-block 90% `[-0.0325,
+0.0933]`.

### The operator's standing instructions, 2026-11-21

- **Edge life means 7 days, 3 months, 1 year.** The operator: *"remember that
  edge life to us means short last 7 days, to last 3 months, max last 1 year."*
  So default a research window to one of those three and say which one a number
  came from. A study pooling four years answers a question nobody is asking,
  because the premise is an adapting process rather than a durable rule.

  **State the arithmetic with any 7-day claim.** At about a dozen trades a day
  the desk makes **~84 in a week**. **250 trades is the desk's minimum for a
  claim** (the operator, 2026-12-31), and it detects only a win-rate edge of
  about **6 points** over the geometric baseline at 95% (±6.2 at a 50% rate).
  A smaller edge needs the **350 to 800** `projecting.Trade.trials` (in
  `quant-research`, `research/baseline/statespace/statespace/projecting.py`)
  reports: 350 sees about 5 points, 800 about 3.5. So **report the detectable
  edge beside every claim**, and read a null at 250 as "no edge of 6+ points",
  never as "no edge". **A 7-day edge can be acted on and never verified**;
  about three weeks reaches 250, and 3 months - near a thousand trades - is
  the shortest window that can confirm a small edge. Saying "it worked last
  week" is a statement about 84 trades and has to be labelled as one.
- **Roles are a first-class idea, and two packages already use them.**
  `quant-research/research/prod/specs/2026-11-21-roles-design.md`
  is the record. `SurpriseEdge(Surprise, ManagedExit, EdgeEntry)` is decision,
  exit and entry composed; statespace splits dispersion from price. What is new
  is `location` and `reaction` from slower frames, a `gauge` from
  `quant-research`'s `projecting.py`, and that **the assignment can change** - including which
  frame holds which role.

  Three constraints came with it and all three are measured. A role must be a
  **distance and not a veto**: confluence as a vote went 271 entries to 1 to 0.
  A rotating assignment must beat **a placebo switching at the same duty
  cycle**, because `strategy-rotation-is-not-timeable`. And a role driven by
  **recent performance is unmeasurable** where one driven by a **volatility
  state** is, since the decay estimator cannot tell a half-life of 10 trades
  from infinity while log volatility reads rho 0.9963 to 0.9995.
- **An edge cannot be detected as stopping inside the window in which it
  stopped.** The operator wants a system that *"can detect when edge is not
  working and deploy another one"*, and the arithmetic refuses the detection
  half: telling one win rate from another needs **1,500 to 3,000 trades**,
  which at a dozen a day is **18 to 36 weeks**. A detector on the edge's own
  P&L fires on noise, and `strategy-rotation-is-not-timeable` has every pause
  rule matching a coin at the same duty cycle.

  Keep the intent three other ways: **condition on a volatility state** rather
  than a score; **run every rule and let the state set the sizes**, which needs
  no switching decision at all; and **detect breaks rather than fades** - a
  venue fault or a gate refusing everything is one event, not a thousand.

### The operator's standing instructions, 2026-12-01

**The desk is a portfolio of many uncorrelated rules, not a search for one
edge.** *"Our philosophy is not around one edge or strategy, we have many
uncorrelated ones to make the equity curve smoother and better."* Several small
rules whose returns do not move together give a smoother curve than any one of
them, and that smoothness is the product.

What follows from it, and it changes how a number is reported:

- **Judge a rule marginally, never in isolation.** The question is what it adds
  to the book, not what it earns alone. A rule that barely breaks even can earn
  its place if it is uncorrelated with everything already running; a rule that
  is strongly correlated with an incumbent has to beat that incumbent, because
  it is not adding a leg, it is doubling one.
- **So a standalone P&L is not a verdict.** Report a rule's correlation with
  the rest of the book beside its return, or the number cannot be acted on.
- **What composition buys is variance, not expectancy.** Averaging uncorrelated
  legs lowers the variance of the sum; it does nothing to the mean. Expect a
  better Sharpe and a shallower drawdown, and do not expect a higher average
  trade. A portfolio argument for a rule whose own expectancy is negative is
  still an argument for losing money more smoothly.
- **Removing a loser can make the curve worse.** If its loss is inside the
  noise and it was uncorrelated, cutting it raises the variance of what is
  left. Check the marginal effect before cutting, and cut on a **mechanism**
  rather than on a short P&L - the Range Break withdrawal rests on the
  generator's construction, and six round trips measure nothing.
- **"Uncorrelated" is measured, never assumed.** Two rules reading the same
  displacement on the same feed are one rule wearing two names. The degenerate
  case is on record: on 2026-11-22 one desk per interval over `15m,1h,4h` took
  the same proposal three times, 100ms apart, which is perfect correlation
  presented as three positions and cost about -768 of a -1,152 loss. See
  `research/docs/surprise-band.md`.
- **This is why the orthogonality of a feed is a reason to trade it.** The V75
  volatility finding - orthogonal to EURUSD and gold on changes - is an
  argument for the synthetic leg on exactly these grounds, not a curiosity.

### The operator's standing instructions, 2026-12-15

**The book's job is consistent profit; the strategies' job is the fat tail.**
*"The goal for the books is to be profitable consistently, not fat tails; the
strategies can do fat tails."* A strategy owns its entry, stop, trail and exit and
is judged on the tail it reaches. The book, `till_infinity/risk/`, owns what no
single rule can see and is judged on consistency: Sharpe, drawdown, and the share
of a day's peak profit it keeps.

- **Book protection is the risk module's job.** *"All our signals can't be wrong at
  once, and there are cases where our book has made a lot but gave back most of it
  because we are only managing exits individually."* On 2026-12-15 the Deriv book
  went +$375 to +$265 with every rule's exit working. Book-level closes go through
  `risk/basket.py` and are carried out by `strategies/_sweep.py`; the planned
  give-back in sigmas, both ways, and momentum-selective closing are in
  `risk/todo.md`.
- **One bet per instrument and side.** Two desks on the same side of the same
  instrument are one bet at double the risk - `bands` on 3m and 5m both bought
  silver on the 10:30 bar the clocks share. The first entry stands; a later one is
  declined and may only make the held position safer.
- **A book rule reshapes, it does not earn.** Under a driftless walk every book
  exit has the same expectation, so measure one against a random close at the
  same duty cycle and report Sharpe and drawdown beside P&L. The record and plan
  are `quant-research/research/docs/book-risk.md`.
- **The fixed caps are meant to become dynamic.** The operator's direction is
  that `TRADING_MAX_POSITIONS` and `TRADING_DAILY_LOSS_FRACTION` give way to the
  book's own sigma rules. Retire them only once a book rule sees *realised* loss
  too: the sigma bands read the floating total, and a day of positions each
  stopped at -1R never shows on them.

### The operator's standing instructions, 2026-12-27

**Not trading is the harder decision, and it is designed, not left to the
signal.** *"It is easy to pick a trade, it is harder not to."* Two levels, said
by the operator in one line: *"when not to trade is strategy level, kill switch
is book level."*

- **A strategy is entry, exits, reason, when not to trade, and order
  management.** Its stand-aside conditions - market state, regime, liquidity,
  spread, volatility, the leader's state, session - are part of the rule and
  sit in the rule's own file.
- **A book has a kill switch.** A book - a family of rules and its own risk,
  such as `room`, NFI, the market makers, `carry`, `graph_arb` - has conditions
  that halt it whole, below.
- **Strict about both.** A condition that is vague, unlogged or unmeasured does
  not count. The audit of what each rule and book has, and lacks, is
  `quant-research/research/docs/rest-and-kill-switch-audit.md`; the decision is
  `quant-research/research/adr/0008-when-not-to-trade-is-strategy-level-kill-switches-are-book-level.md`.
- **The universe is where it starts.** Which instruments a rule may see is the
  first stand-aside condition, and it can be book level or strategy level.

### The operator's standing instructions, 2026-12-28

**The arb family trades one venue at a time, and its universe is set by liquidity, not by a
list.** `graph_arb` and the state-space spreads in research follow the same rules:

- **One venue.** Cross-venue links stay off (`TRADING_ARB_LINK_VENUES`, default off); Bybit
  first, then Binance. Cycles and baskets of any length N are in scope.
- **A quote is admitted when it has at least two pairs at 24h quote volume >= 300k USD on that
  venue**, re-read periodically from trailing data. On 2026-12-28 that admitted 14 quotes on
  Binance (TRY with 88 such pairs, more than USDC's 40) and 6 on Bybit.
- **A pair is admitted at >= 300k USD a day, with no upper cap** - `room`'s `POOL_LOW`, not its
  15M `POOL_HIGH`. A bridge leg back to USDT is exempt and is charged its own spread.
- **Latency is the binding constraint, not code speed.** Single-venue cycles paid at 0 ms and
  lost from 20 ms; production's order round trip is ~150 ms, almost all distance to Bybit's
  engine in AWS Tokyo. Rewriting in Cython or Rust buys nothing until the host moves. The record
  is `quant-research/research/docs/graph-arb.md`; the slower state-space sibling is
  `statespace-arb.md`.

## A rule must know when not to trade

**The operator, 2026-12-25: *"is the market currently favourable for the strategy and/or risk
management? If yes, trade; if no, rest."*** Every rule declares the market it is built for -
trend, range, expansion, two-sided flow - and either the rule or `risk/` rests when the market
is not that one. On 2026-12-25 six of 23 signal rules rested on no signal alone, and the
state gates were off for all 16 rules that reach them.

**The first rest is the deployment.** The Deriv demo fell 8,874 to 2,309 in 7 days; the two
largest losses were `conformal_reversion` on BOOM1000 (-1,990), measured at -0.278R net on
ticks, and `macd_pullback` on the Steps (-1,909), measured at -0.101R net. Never place a rule
on an instrument its last measurement says it loses on.

**Rest is built from what is readable before the trade**: the volatility, trend and regime
states (`risk/volstate.py`), session and calendar, cost against the stop, jump frequency, data
age, venue health, and the book's realised and floating loss. **Not a rule's own recent P&L**:
every pause rule tested matched random pausing at the same duty cycle, and a fade needs 1,500
to 3,000 trades to see.

**Favourable includes the market leader.** The operator: *"BTC not trading above its last 7
days or monthly high"* is a favourable-market reading. A crypto rule may rest on BTC's place
in its 7-day and 30-day range or its 30-day trend; no rule on `main` reads any cross-asset
context yet, and it is measured per rule and coin against a same-duty random rest first.

**Where it lives.** A rest the rule's own signal implies goes in the rule; a state any rule may
select goes in `volstate`, chosen per rule with `TRADING_*_FOR_<RULE>`; book-level halts go in
`risk/` and act through the `RiskEngine`. A gate ships only after its rest beats a random rest
at the same duty cycle, per instrument and deflated.

**A setting with no reader is not a limit.** On 2026-12-25 `Guard.allows` had no caller, so
`TRADING_MAX_POSITIONS`, `TRADING_QUIET_HOURS` and the news gates were set and unenforced; the
volatility screen and session calendar published to no subscriber; the day halt counted MT5
closes only. The profile and the gaps are
`quant-research/research/docs/when-not-to-trade.md`.

**A stand-aside counts only if it is strict.** Four properties, each checkable:

1. **Explicit** - a named reading and a threshold in the rule's config, not a judgement.
2. **Readable before the trade** - nothing the decision bar could not have seen.
3. **Logged when it binds** - a `counts[...]` key and a log line carrying the value
   that bound, so a rule that rested reads differently from one that could not fire.
4. **Measured** - a market-state rest against a random rest at the same duty cycle,
   per instrument and deflated; a fault rest (stale book, dead feed) by a test that
   it fires on the fault, beside a control that it lets a healthy feed through.

A condition missing one of the four is listed as a gap, not credited as a rest.

## Books have kill switches

**A book is a family of rules with its own risk, and its kill switch halts the whole
book.** `room`, NFI, the market makers, `carry` and `graph_arb` are books; each needs
a switch, and none is shared with another book's: `risk/room/halt.py` counts `room`'s
own positions so that other rules' losses on the same venue cannot halt it.

**What may trip it**, each with a number in config:

- a loss over a stated window, realised and floating together;
- a drawdown from the book's own peak;
- a run of consecutive losers;
- a venue or data fault: rejects, disconnects, a reconciliation mismatch;
- stale data: no update inside a stated age;
- slippage or fill anomalies against the price the rule named;
- an inventory or exposure breach.

**Each condition states its action and its reset.** The action is either *stop
entries* or *flatten*, and the choice is written beside the threshold. A day-loss
cap may lift at the day boundary because a day defines it; a persistent fault, a
drawdown halt or an exposure breach resets **by hand only, never on a timer**, and
its state lives in the node's cache so a restart does not lift it. `graph_arb`
(#665, open) keeps its standing halt separate from the day's loss cap for this reason,
so only the cap lifts at midnight.

**A kill switch bounds a loss; it does not forecast.** Every pause rule tested
matched random pausing at the same duty cycle, so a P&L switch is not an edge
detector and is not justified as one. Measure it as a cost: its duty cycle, what it
cut from the left tail, and the expectancy it gave up against a random halt at the
same duty cycle. Faults are breaks - one event - and are tested, not timed.

**Layering.** When not to trade is strategy level; the kill switch is book level.
A filter that could live at either level says which in its design. The universe is
the example and the first condition: a book-level universe (`risk/universe/`) is
the coin set every rule of the book may see, and a strategy-level one is a rule's
own filter over that set. A coin outside the universe is never considered, so
everything else starts from there. The audit and the open follow-ups are
`quant-research/research/docs/rest-and-kill-switch-audit.md`.

## The discovery line

Discovery is a production line, not a sequence of one-off studies. Every idea
moves through the same stations, leaves the same artefacts, and is counted in
the same ledger. The line's output is **a shelf of live, decorrelated rules** -
which is the portfolio philosophy above, made into a procedure.

**The stations.** An idea is not further along than its last completed one, and
a result is reported with the station it reached.

1. **Intake.** A named cause: who trades, when, and why. Write the direction it
   predicts **before** reading data.
2. **Encode.** A causal rule from closed bars or the clock. Nothing that reads
   a bar it could not have seen - see the timing rules below.
3. **Screen.** Against its own matched control, per instrument and never only
   pooled.
4. **Qualify.** The three option reads below, the stop and target grid
   including asymmetric RR, and winners against losers.
5. **Harden.** Overfitting checks, then the deflated Sharpe at the **full**
   trial count.
6. **De-duplicate.** Correlate against everything already on the shelf. A
   duplicate joins an existing family rather than becoming a new rule.
7. **Register.** A pre-registration in `quant-research/research/prod/specs/`,
   committed before any forward trade.
8. **Assemble.** Report what the family adds to the book's Sharpe and its
   drawdown - not its standalone return - and re-register the book when its
   membership changes.
9. **Ship and monitor.** Forward reads per family and for the book. Retire what
   breaks, and record why.

Prefer **breadth of causes** over polishing one rule, and report the funnel:
how many ideas entered, how many passed each station, and what shipped.

### Count every trial, and deflate

**The funnel count is the trial count, and it is what a Sharpe has to be
deflated by.** This repository has swept grids and reported the cells raw - a
seven-cell threshold sweep on 2026-11-21 is on record in
`research/docs/surprise-band.md` with no deflation - and a best cell chosen out
of *n* is not the same number as a cell specified in advance.

So every study reports the **probabilistic and deflated Sharpe ratios, counting
every variant tried**, including the ones that were discarded and the ones
tried in earlier sessions on the same idea. An undeflated best-of-grid is a
lead, never a verdict. State the bar a number has to clear before reading it,
not after.

This is the same argument as `sweep-thresholds-on-the-mean-not-z`, carried one
step further: a z grid faked a ridge at the chosen threshold, and the deflation
is what prices the choosing.

**The function already exists: `expected_max(n)` in
`research/harness/lopezdeprado.py`.** Under the False Strategy Theorem each of
*N* trials is a unit-variance z under the null, so a *selected* best-of-*N* t
has to clear

    E[max_N] = (1 - g) PHI^-1(1 - 1/N) + g PHI^-1(1 - 1/(N e))

before it means anything, and the deflated confidence is `PHI(z - E[max_N])`.
The bar at the trial counts this desk actually runs:

| N | 5 | 10 | 24 | 42 | 84 | 100 | 336 | 1,000 | 5,000 | 20,000 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| t to clear | 1.19 | 1.57 | 1.98 | 2.21 | 2.47 | 2.53 | 2.93 | 3.26 | 3.69 | 4.03 |

**So `|t| > 2` is the wrong bar for anything chosen out of a grid**, and it is
the bar this repo keeps printing. A 42-cell stop-and-target surface needs 2.21.
A seven-bucket sweep across three level sources and four clocks is 84 trials
and needs 2.47. A sequence search over thousands of labels needs 3.7 to 4.0,
which is why `research/ideas/fuzzy_search.py` sets `T_DISCOVER = 3.0` and then
demands confirmation on three held-out instruments - a cross-instrument gate is
the empirical version of the same correction, and a stronger one.

**A twin's best cell is itself a max-of-N draw, so real-best against twin-best
IS the deflation - and real-best against 2.0 is not.** This is the mistake to
stop making. Reporting "best real cell -0.013 at t -1.1, best twin cell +0.026
at t +1.0" and reading the twin as a near-miss gets it backwards twice: the
twin at +1.0 is *below* its own 2.21 bar, and the two maxima are the correct
like-for-like comparison, which says the real surface is no better than a
market with the mechanism removed. Report the trial count beside every best
cell, and say which comparison is doing the work.

**Deflation only tightens claims in the direction the search was pointed.** A
grid swept for a positive edge that returns a *negative* best cell is not
rescued or worsened by the correction - selection pressure was toward +, so a
loss survives it trivially. State the direction the search pointed before
quoting a deflated number, or the correction is decoration.

**On record as reported raw:** `research/docs/surprise-band.md` (a seven-cell
threshold sweep, 2026-11-21), and then again across 2026-12-10/11 in
`excursion.md`, `levels-papers.md`, `deep-4h-rerun.md` and
`deep-15m-rerun.md`, where best-of-42 and best-of-84 cells were printed with
raw t and no trial count. Those studies all concluded null, so no verdict
changes - but a near-miss was read as a near-miss when the bar said it was not
close, and the next study will not be so lucky.

### The three jobs of shuffling, which are not interchangeable

A shuffle does different work depending on what it destroys, and this desk has
used one kind where another was needed (see
`a-block-shuffle-needs-blocks-no-longer-than-the-horizon` and
`the-prior-test-gradient-is-clustering`). López de Prado's own practice
separates them, and so should ours:

1. **Purging and embargo, to stop a leak.** Shuffled k-fold on overlapping
   labels trains on a row's own future. Drop training rows whose label window
   overlaps the test window, then embargo a gap after it (*AFML* ch. 7). Here
   shuffling is the *bug*, not the control. `overlapping-outcome-windows-leak`
   and `overlapping-windows-inflate-permutation-nulls` are this desk's two
   instances.
2. **A block-shuffled twin, to name a mechanism.** The twin answers "would a
   market without property X show this?", and the block length has to be
   chosen so X survives the shuffle while the thing under test does not. This
   is ours, not his - he fits a generative process instead (*AFML* ch. 13's
   Ornstein-Uhlenbeck paths) - and it has earned its place: it is what caught
   the prior-test gradient and the pin-bar definition.
3. **Resampling or deflating, to price the choosing.** CPCV recombines
   *contiguous* groups into many train/test paths (*AFML* ch. 12,
   `cpcv()` in `research/harness/lopezdeprado.py`); the deflated Sharpe prices
   the trial count with no synthetic series at all.

**A twin does not price selection and a deflation does not name a mechanism.**
A study that swept a grid needs both: the twin for the best cell's mechanism,
the trial count for its significance.

### Controls that are too strict are also wrong

Over-controlling is not the safe direction. A control that kills a real effect
costs exactly what a missing control costs, and it is harder to notice because
the output looks like rigour. Five that this desk has been getting wrong in
that direction:

**One twin draw is a null point, not a null distribution.** Every levels and
fuzzy study to 2026-12-11 used a single shuffled catalogue at
`SEED = 20261210`, and then read "real 0.788 against shuffled 0.774" as though
0.774 were the null's *value*. It is one draw from it, with its own sampling
error, and with one draw a gap of +0.014 cannot be told from a gap of zero in
either direction. **Sweep the seed and report the real statistic's percentile
in the twin distribution** - `research/ideas/twin_seeds.py` is the pattern, and
`match-the-statistic-to-the-mechanism` already noted the adjacent symptom
(identical control rows mean a shared seed).

**A dead gradient does not kill a level.** A paper's claim and the smallest
claim the same data could support are different hypotheses, and refuting the
first says nothing about the second. The Chung and Bellotti gradient is
clustering - the twin's slope matches the market's - but the *mean* bounce
rate across the same buckets sat above every twin draw, and that uniform
premium was never tested because a flat gap was read as no gap. **State both
statistics: the slope and the level.** Killing a published claim is a result;
killing every claim in its neighbourhood is a habit.

**Never charge cost on an existence test.** `a-shorter-clock-multiplies-cost-
in-r` puts the same spread at 19x dearer at 15m than 1d, and the floors are
0.062 ATR per round trip at 5m against 0.006 at 4h. A structure worth +0.03
ATR is real and invisible under a 5m floor, so a cost-charged null at 5m is not
a statement about the market. **Report gross beside net: the null goes on
gross, the verdict goes on net.** A sub-cost structure is still information -
it can compose with another, or live on a cheaper instrument or clock - and
`the-book-is-composable-judge-rules-marginally` is what it has to answer to.

**Do not drop to non-overlap when the variance is what is broken.** Overlapping
outcome windows inflate significance - `overlapping-outcome-windows-leak`, an
AUC of 0.79 that was really 0.51 - and the reflex fix here has been to keep
only non-overlapping events, which threw 91,011 touches away to reach 7,523
trades and then read t < 2 as a null. **The leak is in the standard error, not
the sample.** López de Prado's answer (*AFML* ch. 4) keeps every row and
weights by average uniqueness, resampling with the sequential bootstrap; a
cluster-robust error over non-overlapping blocks is the cheap version. Discard
92% of the data only after saying what the test's power became.

**A cross-instrument gate must be cost-matched.** Confirming a EURUSD 15m
pattern on XAUUSD is not a stronger test, it is a different one:
`exotic-spreads-are-a-whole-bar-range` has round trips at 0.40 to 0.97 of a
whole bar range on some instruments. A failure there can be the cost floor
rather than an absence, so **print each confirming instrument's floor in the
same units beside its t**, and do not count a cost-blind instrument as a
refutation.

And the small one that follows from the section above: **a top quintile is a
best-of-five**, so its t faces a bar of 1.19, not 0.

### A bar-fed engine fills at the bar that decided the trade

**Submitting an order from `on_bar` does not get you the next bar's open.** A
simulated venue holding only bars matches a new order against the newest price
it has, which is the close of the bar just processed - so a rule specified as
"enter at the next open" silently gets the deciding close. `corpus.py::_quote`
has said so since it was written ("a rule whose entry is specified as the
*next* bar's open gets this bar's close plus the spread instead"), and that
docstring was not enough: a fresh harness walked into it again on 2026-12-11
and only a fill-price assertion caught it.

Measured there: the deciding-close fill was **0.53 per-side costs better** than
the next-open convention, about 0.08% a trade, because a trend signal keeps
going overnight. Favourable, which is why nothing looks wrong.

So **assert the fill price against the price the rule names**, every time, and
report the signed difference in units of the per-side cost. Where the engine
cannot be made to fill where the rule says, run both arms and bracket it - one
strictly better and one strictly worse - and a verdict both arms share does not
depend on the semantics. **Every rule in `strategies/` is exposed to this**:
each decides in `on_bar` and enters at market through `_enter` (see
`strategies/_entry.py`), so its backtest fill is the deciding bar's price
unless the test asserts otherwise. The research layer enters the bar after the
one that resolved.

### Mirror the series rather than writing the short rule twice

A long/short rule pair is one rule on two series if the short side is computed
on the **negated chart with high and low swapped**. Then `signal()` has one
code path, every threshold is symmetric by construction, and an asymmetry bug
is not something tests have to find because it cannot be written. Borrowed
2026-12-11 from an external bot whose four daily setups share a single signal
function this way, verified against a reimplementation on 9,815 signals - the
verification was *possible* in an afternoon because the function is pure: no
state, no clock, no I/O, and the same function imported by its backtest and its
live bot.

Two more from the same source, both cheap:

* **A missing-data warning names the direction of the bias and the fix**, not
  just the gap: "no funding for 12 coins, simulated at zero, which flatters
  longs in a bull market; run `fetch-derivs.ts`".
* **A universe control is not a detector control.** State survivorship in the
  harness header with its direction, and run a second arm on a universe that
  includes what got delisted.

### Price the bracket: three reads that separate a signal from drift

A stop and target pair **is a double-barrier knock-out**. MFE and MAE are a
lookback, and scaling out is an Asian payoff. This desk already prices
barriers - `projecting.py` in `quant-research` emits the forward distribution, and the
rule trades a 2R target on a 2-vol stop - so the bracket's own fair value is
computable and must be reported beside the realised R:

- **Fair value.** What the bracket is worth under a driftless walk at the
  trailing drift and variance, reported as **R minus fair**. This is the
  general form of a lesson already on record: `a-return-rate-is-geometry`
  found the origin's 82% return rate matched by a distance-matched placebo on
  every class, and a walk reading 0.825. Fair value prices that geometry
  instead of rediscovering it per study.
- **Antithetic pairing.** Each trade against its mirror - **same time, opposite
  side**. This is strictly stronger than the coin twin this repo already uses:
  a coin randomises the direction and cancels drift in expectation, while a
  mirror cancels it exactly, trade by trade, and so isolates the direction
  choice rather than averaging over it.
- **Control variate.** R with the contemporaneous market move regressed out,
  with the beta taken from random entries. It removes variance rather than
  bias, which is what makes a small sample readable.

**A rule whose edge survives in none of the three is the market's drift, not a
signal.** Report all three or the number cannot be acted on.

### Pre-registration

**A pre-registration is committed before the first forward trade, and is never
edited afterwards.** It names the rule, the window, the read date, the minimum
sample, and what would refute it. A journal written after the result is a
record; only a file that existed beforehand is evidence about the choosing.

Correcting a pre-registration means writing a new one that says what changed
and why, leaving the first in place. `show-power-before-reporting-a-null`
applies to it: say where the test goes blind before it has an answer to report.

## A strategy is entry, exits, reason, when not to trade, and order management

`quant-research/research/adr/0006-a-strategy-is-entry-exits-reason-and-orders.md`
is the record, extended by ADR 0008 with the fifth part; this is the short form. A rule is **one file** subclassing
`nautilus_trader` `Strategy` directly, with no base class of ours between, and
its configuration is typed fields on a frozen `StrategyConfig`.

- **Entry is a transition, not a state.** A signal is a pure function of
  indicator values returning `+1 / -1 / 0`; the entry is that value *changing*.
  Holding `+1` for fifty bars is one entry, not fifty.
- **Exits come from two places and only one is a signal**: the signal turning
  against the position, and **the stop, which the venue holds**.
- **Reason is the strategy's own** - it logs why it acted or declined rather
  than returning a `Refusal` for a base class to journal.
- **When not to trade is the strategy's own** - its stand-aside conditions
  are in its file, strict in the four ways above, and the universe it trades
  is the first of them. Halting the whole book is the book's kill switch.
- **Order management is the strategy's**, through
  `order_factory.bracket(..., sl_trailing_offset=...)`, or
  `trailing_stop_market()` where the rule has no target.

**Indicators are registered, never driven** - `register_indicator_for_bars`
and the framework updates them. An indicator may serve the signal, the stop
distance or the size, and those are different consumers: in `bands` (now in
`quant-research`) the ATR sets the stop and the size and never appears in the
signal.

**`risk/` is an `ExecAlgorithm`, not a base class.** An order carries
`exec_algorithm_id` and the algorithm sees it before the venue, with
`submit_order`, `spawn_market`, `modify_order_in_place`, `cancel_order`,
`cache` and `portfolio`. Book-level limits belong there because they are
book-level and need no inheritance to reach every rule. **Read-only concerns
are `Actor`s** - an `Actor` has no `submit_order` at all, so journalling, the
session calendar and the volatility ranking cannot accidentally trade.

Every rule now lives in `till_infinity/strategies/`, one file each, and the
retired implementations are gone - they are kept in `quant-research` under
`research/retire/`, and rules production does not run moved to
`research/2026-12-26/`. The default book is `("room",)`, so a rule is
nameable in `TRADING_STRATEGIES` without being traded.

**Three families have their own subpackage, and a rule of that family goes
there, never at the top level:** market making in `strategies/mm/`, crypto
rules (the NFI ports and the crypto book's legs) in `strategies/nfi/`, and
option strategies in `strategies/options/` - on every venue, crypto and
Deriv alike. The options family moved to `quant-research` on 2026-12-26 and
`strategies.options` is in `RETIRED` in `tests/test_service_boundaries.py`, so
a returning option rule removes that entry in the same commit. Shared code for
a family stays in its package as a `_module.py`; the package walks recurse, so
a rule placed there is registered and tested like any other.

**The count that matters is not the rules; it is what the ports do not carry.**
Sizing is closed except for `inventory_skew`: every other listed rule sizes
from its stop, and `tests/test_rules_are_sized.py::PENDING` says why that one
cannot - until it can, `realised / risk_money` is not an R for it. What a port
may still lack is the warm pass, an entry style, session awareness, and
journalling with refusal accounting; check each rule rather than this list. That list is what
stands between a port and a live rule.

**A shared detector moves rather than being retyped**, into `facts/` or
`indicators/` - as `crossing.py`, `triangles.py`, `accounts.py`, `har.py` and
`structure.py`'s causal `Fold` all did. A retyped detector drifts from the one
that was measured, and the drift arrives as a better number rather than as a
failure.

**The migration is gated on one measurement that has not been made: whether a
Nautilus trailing stop survives the MT5 bridge.** The bridge has its own
trailing handler and `market-execution-ignores-sl-tp` records execution
semantics differing per instrument.

## An indicator's scale is a contract, and nothing carries it

**Check what an indicator emits before comparing it to anything.** Drive it and
print the range. Every value in this stack is a `float`, so a fraction and a
percentage are indistinguishable to the type checker, to `ruff` and to a reader
who knows the convention and assumes the library shares it.

`nautilus_trader`'s `RelativeStrengthIndex` emits **0..1**. Two rules compared
it against a conventional `30`/`70`, which the scales can never meet, and the
failure was silent and asymmetric:

- `reading < 30` is **always** true, so the oversold gate admitted every
  candidate and rejected nothing;
- `reading > 70` is **never** true, so the overbought side could not fire.

`bb_reversion` was therefore a long-only rule with a dead filter - 179 longs and
**0** shorts over 3,000 bars, against 146 and 142 once scaled - and `rsi`, whose
sides are both crossings rather than levels, fired nothing at all. Nothing
raised. An engine probe over 400 bars reported `rsi` as **quiet**, which is
indistinguishable from a rule correctly declining in a calm market.

`_cross.percent` was the rescale (it moved to `quant-research` with those
rules), and `tests/test_indicator_scales.py` asserts each indicator's range
against the indicator itself. A failure in the first does
not mean adjust a constant - it means the contract moved and every rule reading
that indicator needs re-reading.

**Two neighbouring traps in the same library.**
`MovingAverageConvergenceDivergence` is the difference of two means and carries
**no signal line**; its third positional argument is a `MovingAverageType`, so a
signal period passed there silently configures the inner average and the
indicator never initialises - and it fails inside the framework's indicator
dispatch, *below* the handler, where `@guarded` cannot contain it. And a
`StrategyConfig` is a frozen msgspec `Struct`: give one an `__init__` and it has
no `__struct_fields__`, so `Leaf.fields()` reads it as accepting nothing and the
node fills none of it.

**What to do.** Drive every new indicator on a series at a realistic price -
never 1.0, where a scale factor is the identity - assert its observed range in
`tests/test_indicator_scales.py`, and make the probe that exercises a gate
**prove it reached the threshold** before any reading of what the rule did. A
rule that never fires and a rule that correctly declines produce the same
transcript.

## The data ceiling

`node/data/corpus.py` fills the catalogue from the local store. It holds about
**76 days of 15-minute bars** for six feeds, and under **six days** of 1-minute
bars. The bars are recorded; the quotes are modelled, one per bar at the
measured median spread **for that feed on that venue, never pooled**.

So the catalogue settles mechanics, firing rates, cost sensitivity and whether
an implementation matches its spec. **It cannot settle an edge.** Do not invent
a spread for a feed that has none — a result priced off a guessed spread is the
one result that looks like a measurement and is not.

## Engineering principles

Each line is a constraint, its reason, and what enforces it; *review only*
marks one nothing enforces yet.

- **One owner per decision.** A rule owns its entry, stop, exit and when not
  to trade; `risk/` owns what crosses rules; `node/` composes and decides
  nothing. Two owners of one decision drift, and the drift trades. See *A
  strategy is entry, exits...* and the 2026-12-15 instructions.
- **Dependencies point down**: `utils`, `facts` < `indicators` < `risk` <
  `strategies` < `node`, with `venues` beside the strategies and below the
  node. A layer that imports upward cannot be reused or tested without what
  it reaches. `tests/test_service_boundaries.py` parses every import; an
  upward edge goes in `DEBTS` with what pays it, and two are there today -
  `strategies/_spot.py` and `strategies/mm/_quoting.py` asking `venues.kind`.
- **Types at the boundaries.** A config is typed fields on a frozen
  `StrategyConfig`; a consumer names what it reads as a `Protocol` in its own
  package (`risk.sizing.Sizable`) rather than importing the producer's class.
  CI runs mypy over `[tool.mypy] files` in `pyproject.toml`; a package joins
  when it reaches zero errors and never leaves to make a build green.
- **Fail loudly; contain only at the handler.** `strategies/_record.guarded`
  is the one place a rule's exception is swallowed, and it writes a `bug`
  note first. Anywhere else an `except` either re-raises, logs at warning or
  above, or returns a value its caller checks. *Review only*: on 2026-12-27
  29 `except Exception` blocks returned a default or passed with no log.
- **Configuration is parsed once and refused at start.** A bad value found at
  startup costs a failed deploy and a rollback; found on the first trade it
  costs money. A new key goes through a settings module, not a bare
  `os.environ` read, and `tests/test_env_example.py` holds `.env.example`
  against the readers in both directions.
- **State survives a restart.** Every deploy is one (see *Always a branch*),
  so anything a rule holds across bars is rebuilt from the venue or the
  cache on start - the broker is the record, not the journal. *Review only.*
- **Small and reversible.** One change per PR; a new rule is nameable in
  `TRADING_STRATEGIES` without being traded; `scripts/deploy.sh` keeps the
  old container and restores it when the new one is not healthy in time.
- **Every gate has a test, a control and a mutation.** The control shows it
  lets something through (see *Tests*); the mutation is the edit that must
  turn it red, run once by hand. The layer test read imports with a regex and
  passed both upward edges above; writing `from ... import venues` into a rule
  as a mutation would have shown it.
- **A refusal is counted and named.** A rule that never fires and one that
  correctly declines leave the same transcript, so every decline goes through
  `strategies/_record.refusal` with its reason, and the node's health is
  what `node/probe.py` reads for `HEALTHCHECK` and the deploy waits on.
- **Dead code leaves, after checking both repositories.** `quant-research`
  pins this package, so a definition with no reader here may still have one
  there. Delete only what neither repository names.

## Commands

```sh
uv run pytest -q                 # the suite, several minutes
uv run ruff check                # no path argument
uv run ruff format --check       # no path argument, and not implied by the above
uv run --with mypy==2.5.0 mypy   # the typed packages, as CI runs it
```

- **Run both lint commands, with no path.** CI runs the format check, and
  `ruff check` passing does not mean `ruff format --check` passes.
- **Never `ruff format` a directory.** `research/` is CI-excluded and a
  directory run reformats ~100 unrelated files.
- `uv run ruff check --isolated --select F821` over `research/` before a run
  there — `ruff check .` is blind to it.
- **Do not edit files while the suite runs.** A mutating tree reports phantom
  failures.

## Operations

- **Never run heavy compute on `tis`** — it has 2 cores and shares them with
  the live desk. Read `~/till-data` on the host at `nice -n 19 ionice -c3`;
  never `docker exec` into the desk's cgroup, which can OOM it.
- Production ops go through `.secrets/tis.sh`, because permission rules match
  the **start** of a command string.
- Judge the desk on the broker, not the journal.

## Commits

- **No `Co-Authored-By` trailer, ever**, including when a tool or session
  instruction supplies one.
- PR descriptions end with
  `🤖 Generated with [Claude Code](https://claude.com/claude-code)`.
- Commit only when asked.

### Always a branch, always a pull request

**Work on a branch and merge to `main` through a pull request. Never commit to
`main` directly**, however small the change and whoever asked.

The reason is specific to this repository rather than general hygiene: `main`
is what `deploy.yml` deploys, **every deploy is a restart, and every restart
costs a backfill**. Four deploys in one afternoon on 2026-08-14 took the level
pipeline down for four hours, one of them for a docs-only commit. A commit
straight to `main` is therefore a deploy decision taken without review, on a
desk holding live positions.

So, each time:

1. Branch before the first edit, named for the change.
2. Commit there, in whole steps.
3. Open the PR and let CI run. CI is the only place lints are trustworthy -
   `broken-rustup-toolchain` means clippy cannot run locally - so a green
   local run is not a green build.
4. **Never merge it yourself.** The operator merges, because merging is
   deploying.

This holds for the private research repository too, where the reason is the
opposite and just as strong: nothing there deploys, so a PR is the only point
at which a method gets read before its result is quoted.

## Kills

What died, and what killed it. A refuted idea is a result: it stops being
re-proposed, and the method that refuted it transfers.

### Trades

**fade-to-value as a displacement thesis.** Giving "value" a definition - the
origin candle of a displacement - turned the 82% return rate into a target hit
rate. Traded *from* the zone it was negative everywhere; traded *toward* it,
**0 of 105 cells** had a positive lower bound across four entry rules, five
stop pads and four body thresholds; as a filter on origins it read +0.120R on
477 trades at 1d, +0.017R on 985 at 4h and **-0.007R on 2,786 at 1h** -
shrinking as the sample grew and reversing on the largest.

Killed by the stop: 89-91% of fades were stopped before the target arrived.
Price does return 77-81% of the time, but that is measured with no stop and 300
bars, and the trade has a stop and sixty. Confirmation raised the hit rate from
31% to 48% and dropped reward from 1.88 to 0.94 - it bought hit rate at almost
exactly the fair rate, which is `1/(1+N)` doing what it does, and why "improve
the entry" was never the answer.

**The one surviving positive cell.** `impulse_back` at a 0.70 body on 1d, the
only cell of sixty with a positive mean R at **+0.036**. Widening 16
instruments to 29 took it to **-0.028**. The sixteen reproduced exactly, so
neither run was mismeasured: a result that reverses on thirteen more
instruments was a property of those sixteen.

### Tidy-ups that would have been bugs

**"`displace` and `DISPLACE_C` are the same rule."** Over 131
instrument-timeframes and 2.0M bars they fire at similar rates (21.6 against
18.9 per 1k bars at 1d) and agree on about **a quarter** of their union.
`DISPLACE_C` grades a body against the last ten bars' - "big for lately" -
while `displace` wants a share of the bar's own range - "decisive in itself".
The same shape had already appeared between `origins` and `displacement`,
agreeing 59-78%. **Two detectors with the same name are usually two
detectors.**

**"`facts/structure.Fold` and `indicators/turns.TurningPoints` are one class
written twice."** They confirm swings the same way and find **the same
pivots** - 617 distinct highs each over 6,000 bars, agreeing on 99.8%, and the
0.2% is entirely the first few bars, where one spells "nothing confirmed yet"
as `0.0` and the other as `nan`. So deleting one looks obvious.

Their **trend readings agree on 54%** and say opposite directions on about
800 bars of 8,000. `Fold.trend` is a latching state machine: both swings
higher sets +1, anything else **keeps the previous value**, and a change of
character flips it. `TurningPoints.reading` is stateless: `up` only while a
higher high and a higher low both hold, `""` the moment the ordering is mixed.
Swapping the `smc-zones` gate from the first to the second would refuse on
~37% more bars and take the opposite side on ~9% - a different rule, not a
consolidation, and `smc-bos-causal` was measured on the first.

The duplication that *is* real is the folding: a desk running both computes
the same pivots twice per feed. Share that layer; leave the readings alone.
`tests/test_two_swing_detectors.py` (in `quant-research` under
`research/2026-12-26/tests/` since that move) pins all of it, and each assertion
fails loudly if the two definitions ever converge, so the pin cannot go stale
silently.

**Merging the MCFL service into structures.** MCFL imports nothing from
`structures` while `trading` imports it in five modules, so merging would turn
"no path to a broker" from something the import graph enforces into a
convention someone must remember. The real duplication is at the definition
level, and the fix is one directional dependency rather than a merge.

### Architecture

**Force, quality, decay and pressure as Kalman dimensions.** You cannot
estimate more latent states than the observations identify. A level sees one
scalar per touch and a handful of touches in its life, so an eight-dimensional
state tracks the prior and then reports confident numbers for quantities the
data never constrained - **and that failure is silent**. What survived is
`(price, slope)`, gated until it clears three sigmas of its own posterior.

**Zone width as a Kalman dimension.** Dead on the observation model, not the
arithmetic: **width is not observed.** What is observed is a hit or a miss, and
`|touch - centre|` - half-normal at best. A linear-Gaussian filter over width
assumes the thing the band exists to stop assuming. Kalman for the centre,
conformal for the width.

### Retractions

Kept because a log of other people's dead ideas is marketing.

**"The gate earns its keep."** I measured production's retrain gate as a
contest and reported gating beating deploy-everything. The real rule is a
**tolerance**, `GATES["vs_champion"] = 0.01`. Under it the gate wins at 14 days
by 0.23% and loses at 28 and 56, with **23 of 25 challengers promoted**. A 1%
tolerance on a quantity whose whole spread is 1.5% is one nearly everything
clears.

**"The slope change is conservative."** I wrote that a level which never earns
a slope behaves as before. The covariance was propagating into `variance`
ungated, so **every zone got wider**, including levels with no slope. A
non-trending level is now bit-identical to the old filter, pinned against a
verbatim copy.

**"`CONFIDENT_TOUCHES` is the shrinkage parameter."** It appears in one `if`,
choosing between two wordings of a string, and affects no number. The shrinkage
is `PRIOR_WEIGHT = 4.0`. The argument survived on the wrong constant.

**A near-miss.** The first 2D filter gated the covariance propagation as well
as the mean's. The off-diagonal is the only thing that lets a slope be learned,
so it reported `slope = 0.0000` forever and **looked healthy doing it**. Caught
by printing the number rather than trusting the tests.

### What does the killing

- **The duty-cycle control.** Random gates keeping the same share. On a
  net-negative book any rule that trades less shows a profit improvement, so
  the headline carries no information.
- **The barrier test.** Did price reach the target before the stop, inside a
  holding period a desk would accept. Base rate 48.6%.
- **Widening the universe.** Sixteen instruments to twenty-nine killed the only
  positive cell in a sixty-cell sweep, and cost a rerun.
- **The placebo level.** An ordinary prior extreme at a similar distance with
  no imbalance behind it. Without it a study of gap edges measures mean
  reversion and reports it as structure.
- **A test that a published feature has not gone near-constant.** It caught two
  unrelated errors on the same feature hours apart; neither looked like what it
  was, and both surfaced as a distribution collapsing.
- **Reading the code instead of the name.** `CONFIDENT_TOUCHES`, and
  `fade-to-value` already trading origins, which changed the question before
  any measurement ran.

### Alive and unproven

The slope, the calibrated zone width, the estimated `PRIOR_WEIGHT`, six new
formation kinds. **None has been measured against outcomes.** Each ships behind
a guard that makes a cold or thin book behave as it did before. That makes them
safe; it does not make them right.
