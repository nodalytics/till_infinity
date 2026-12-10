# FuzzyCandlesticks, measured three ways: where the information is and what it costs

Run 2026-12-10. Code: `research/ideas/fuzzy_grid.py` (the parameter sweep and
the model families), `research/ideas/fuzzy_shapes.py` (the composite-label
search), `research/ideas/nb_decompose.py` (the one positive arm, taken apart).
Data: EURUSD 5m and 15m from `~/till-data/ema-eurusd` (2018-10-23 to
2026-11-12) and 4h from `~/till-data/deep-eurusd` (1999-01-04 to 2026-09-18).

Nothing here is in production.

## The question, and the framing that was handed with it

A human asked, on 2026-12-10, what parameters `FuzzyCandlesticks` wants for
scalping, whether multi-period stacks help, whether it composes with
`AverageTrueRange`, `VolatilityRatio`, `KeltnerPosition`, `DonchianChannel`
and `Swings`, whether it works as input to an ML model, and whether composite
labels surface specific shapes that move price.

The framing that came with it is right and worth keeping in front of every
number: **this is a descriptive feature extractor, not a signal generator.**
There is no best parameter set in the abstract, only whether an encoding
carries information about a payoff.

## The cost floor, which decides most of this before any fit

| clock | ATR/close | round trip in ATR |
| --- | ---: | ---: |
| 5m | 0.00028 | **0.062** |
| 15m | 0.00053 | **0.033** |
| 4h | 0.00310 | **0.006** |

A 10x range on one instrument, at the desk's measured median spread of
1.756e-05. `a-shorter-clock-multiplies-cost-in-r` is the note; this is the
number. A shape that moves price 0.04 ATR is a trade at 15m and is not one at
5m, and that single fact explains most of what follows.

## The parameter sweep: nothing in the grid matters

Fifteen cells, periods 10 to 100 against the three threshold sets the question
proposed - `default` (0.5, 1.0, 2.0, 3.0), `sensitive` (0.3, 0.8, 1.5, 2.5),
`strict` (1.0, 1.5, 2.5, 3.5) - scored by a logistic model on the sign of the
next four bars, out of sample, cost charged.

At **5m**, 149,790 rows and 59,916 trades a cell: every one lands at AUC 0.504
to 0.505, with a top-minus-bottom quintile spread of about **0.035 ATR** and
net R of **-0.052 to -0.061 at t -8 to -10**.

**That is the useful result and it is not a null.** The encoding carries a
genuine directional tilt of roughly 0.035 ATR, concentrated almost entirely in
the top quintile, and the round trip costs 0.062. The signal is real and about
half the spread, which is a more informative answer than an absence.

At **15m**, where the round trip is 0.033, the same spread is now about the
size of the cost and the best cell lands at **-0.0024 R, t -0.2** - breakeven.

Three direct answers:

* **Parameters barely matter.** All fifteen cells sit within 0.006 of each
  other on AUC. `strict` with a long period is marginally best. The ceiling is
  cost, not encoding, so the tuning advice has almost nothing to act on.
* **Multi-period stacking hurts.** `stack 10+30+100`, fifteen ordinals at
  once, reads AUC 0.5060 against 0.5101 for the best single period.
* **It does not compose.** `composed` - the five indicators with **no fuzzy
  features at all** - scores the highest AUC in the table at 0.5128, and
  adding the fuzzy stack on top drops it to 0.5093. Whatever is there, the
  five indicators already carry.

## The model families: one of them sees something the others cannot

A linear model on ordinals can only read a **monotone** effect per column -
"more body is more bullish". An impulse candle is not monotone in any single
column; it is a **conjunction**. So a logistic null is not evidence the
encoding is empty, and five online families were run on the identical
predict-then-learn protocol.

15m, feature set `both`, four-bar horizon, 19,942 trades:

| family | AUC | q1 | q5 | net R | t |
| --- | ---: | ---: | ---: | ---: | ---: |
| logistic | 0.5093 | -0.001 | +0.012 | -0.0300 | -2.7 |
| hoeffding tree | 0.5094 | -0.013 | +0.023 | -0.0191 | -1.7 |
| **gaussian naive Bayes** | **0.5219** | **-0.046** | **+0.064** | **+0.0180** | **+1.7** |

Naive Bayes fits a class-conditional distribution per column rather than one
weight, so it can represent "this column is extreme in **either**
direction" - which is what a candle shape mostly is. It is the only arm in the
whole fuzzy line with positive net R, and a monotone 0.11 ATR quintile spread
against a 0.033 ATR round trip.

It then passed both checks that could have killed it:

* **The valid twin reads chance.** AUC **0.4966**, net -0.0283. So the signal
  needs the real order of bars; it is not bar geometry.
* **Both chronological halves hold.** First half AUC 0.5214 at +0.0115 R,
  second 0.5225 at +0.0307, with the quintile monotonicity intact in each and
  the AUC stable to a thousandth.

It is **not a finding**, and the decomposition below says why rather than
leaving it at "t is 1.7".

### The decomposition: neither half carries it, and the whole is not separable

`nb_decompose.py` split the feature set three ways on all three clocks, with a
block-1 twin on every row. At 15m, 19,942 trades a cell:

| feature set | columns | AUC | net R | t | twin AUC | twin net R |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| fuzzy only | 15 | 0.5126 | **+0.0023** | 0.2 | 0.4979 | -0.0322 |
| composed only | 8 | **0.5225** | **+0.0034** | 0.3 | 0.4986 | -0.0296 |
| both | 23 | 0.5219 | **+0.0180** | 1.7 | 0.4966 | -0.0283 |

**Neither part earns anything alone.** The AUC lives almost entirely in the
composed indicators - 0.5225 against the fuzzy columns' 0.5126 - but the P&L
is in neither: +0.0023 and +0.0034, both flat. Only the combination reads
+0.0180, and with a standard error near 0.0106 that sits about one standard
error from +0.0034. The three cells cannot be told apart from each other or
from zero.

The other clocks agree with zero or worse. At 5m, `fuzzy only` reads -0.0450
at t -7.0 and `composed only` -0.0104. At 4h everything is negative -
`both` -0.0251, `fuzzy only` -0.0504 - and the `fuzzy only` twin reads +0.0060,
which is to say it **beat** the real arm.

So the one positive arm in the line is one clock of three at t 1.7, whose two
components each read zero. It is a failure to establish an effect rather than
a refutation of one, and it is not a result.

### What the twin column says, which is exact

Real minus twin at 15m: 0.0345 for `fuzzy only`, 0.0330 for `composed only`,
0.0463 for `both`. **The round trip at 15m is 0.033.**

The twin has no cross-bar order to learn from and loses almost precisely the
spread, -0.028 to -0.032, which is what a no-information model should do. The
real arm lands at zero. So the entire economic value of these features is the
spread: **they earn back what they cost and nothing more.**

That is the fourth independent arrival at the same number in this file. The 5m
sweep found a 0.035 ATR tilt against a 0.062 cost. The shapes search found real
coarse-grain information smaller than the spread. The pin bar earned +0.359
in-sample and -0.0246 out ([`pin-bars.md`](pin-bars.md)). And the best model
over the richest feature set recovers the spread exactly.

The AUC is real throughout - 0.51 to 0.52 against a twin pinned at 0.498, on
49,859 rows, consistently. There **is** information in candle geometry about
the next four bars. It is the size of the transaction cost.

## The control that was wrong, and how wrong

The levels studies on this desk shuffle **30-bar blocks** of whole bars, which
keeps some volatility clustering alive. For a forward return over 1 to 4 bars
that is fatal: two bars `h` apart sit inside the same block unless they
straddle a boundary, so at block 30 and h 4 about **87% of the pairs survive
the permutation** and the twin reproduces the relationship under test.

The size of the error, measured on the same data:

| 5m, h=1 | buckets | real \|t\|>2 | **twin b=1** | twin b=30 | arithmetic null |
| --- | ---: | ---: | ---: | ---: | ---: |
| coarse | 9 | **7** | **0** | 6 | 0.4 |
| medium | 83 | **24** | **3** | 22 | 3.8 |
| full | 403 | **53** | **21** | 47 | 18.3 |

The block-30 twin reproduces 22 of 24 and 47 of 53 - it would have reported a
flat null. The **block-1** twin, whole bars shuffled singly so every bar shape
stays real and no adjacent pair lives, lands on the arithmetic null almost
exactly: 0, 3 and 21 against 0.4, 3.8 and 18.3. That agreement is worth as
much as the finding, because it validates the null arithmetic and the twin
against each other.

## The composite-label search, and where it starts manufacturing

The proposal was to collapse the five ordinals into one label, bucket the
forward return by it, and print the shapes with `n >= 30` and `|t| > 2`. That
procedure cannot fail: the full label space is 1,680 shapes, a few hundred
clear 30 samples, and the null expects 4.55% of whatever is tested to clear a
two-sided t of 2. So granularity was swept, with the valid twin and the null
beside each row, and an in-sample-to-out-of-sample carry that re-measures the
selected shapes on the second half **without re-selection**.

Real \|t\|>2 against twin b=1 and the null, with the carry rate:

| clock | h | grain | buckets | real | twin | null | carry |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 5m | 1 | coarse | 9 | **7** | 0 | 0.4 | 1.00 |
| 5m | 1 | medium | 83 | **24** | 3 | 3.8 | 0.65 |
| 5m | 1 | full | 403 | 53 | 21 | 18.3 | 0.70 |
| 5m | 4 | medium | 75 | **14** | 1 | 3.4 | 1.00 |
| 5m | 4 | full | 349 | 28 | 17 | 15.9 | 0.70 |
| 15m | 1 | coarse | 9 | **4** | 0 | 0.4 | 1.00 |
| 15m | 1 | medium | 74 | **12** | 6 | 3.4 | 0.73 |
| 15m | 4 | medium | 71 | **10** | 4 | 3.2 | 0.83 |
| 15m | 4 | full | 235 | 17 | 12 | 10.7 | 0.58 |
| 4h | 1 | medium | 62 | 4 | 3 | 2.8 | 0.33 |
| 4h | 1 | full | 164 | 8 | **9** | 7.5 | 0.50 |
| 4h | 4 | medium | 43 | 2 | **5** | 2.0 | 1.00 |
| 4h | 4 | full | 73 | 6 | 5 | 3.3 | 0.00 |

Three things fall straight out:

* **The information is in the coarse encoding.** Direction and body alone beat
  the twin 7-to-0, 14-to-1, 4-to-0. That is not multiplicity; nine buckets
  cannot manufacture seven significant results against a null of 0.4.
* **The full grain is mostly multiplicity.** 53 against a twin's 21 and a null
  of 18.3 is a real excess but a small one, and at 4h the twin **beats** the
  real market (9 against 8, 5 against 6). The carry rate falls with grain -
  1.00 coarse, 0.65 to 0.83 medium, 0.58 to 0.70 full - which is the signature
  of a mixture getting more diluted as the labels get finer.
* **4h is null throughout.** Real, twin and arithmetic null all agree. Like
  Chung and Bellotti's level effect in
  [`deep-4h-rerun.md`](deep-4h-rerun.md), this is a fast-clock phenomenon, and
  the fast clocks are where the spread is worst.

## The pin bar, which is the one shape family worth another run

`net` in what follows is `|R| - cost`, so a negative `R` is a **short** signal
and its `net` is what the short earns. At 15m the round trip is 0.036 ATR.

15m, four-bar horizon, the strongest `medium` shapes with both halves beside
them:

| shape | n | R | t | net | IS R | IS t | OOS R | OOS t |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `dir-1 body1 upper0 lower3` | 239 | **+0.359** | 3.5 | **+0.319** | +0.209 | 1.6 | **+0.538** | **3.3** |
| `dir1 body1 upper1 lower3` | 1,238 | -0.149 | -3.3 | +0.113 | -0.158 | -2.7 | -0.140 | -2.0 |
| `dir-1 body4 upper0 lower1` | 529 | +0.182 | 2.7 | +0.143 | +0.277 | 2.8 | +0.081 | 0.9 |
| `dir1 body2 upper2 lower1` | 1,383 | -0.104 | -2.6 | +0.069 | -0.106 | -2.0 | -0.102 | -1.7 |
| `dir1 body1 upper3 lower1` | 1,244 | -0.106 | -2.5 | +0.071 | -0.036 | -0.6 | **-0.179** | **-3.0** |

Read the first and the last together. `body1 upper0 lower3` is a **small body
with a large lower wick and none above** - a hammer - and it is followed by
+0.36 ATR *up* over four bars, strengthening out of sample to +0.538 at t 3.3.
`body1 upper3 lower1` is its mirror, a small body with a large upper wick - a
shooting star - followed by -0.18 ATR *down* out of sample at t -3.0. Both
clear the cost by three to ten times.

That symmetry is what makes it worth another run rather than a curiosity: the
two halves of one mechanism, in opposite directions, each holding out of
sample. And `till_infinity/indicators/fuzzy.py` anticipated exactly this in
its own docstring - "the price-action literature describes a pin bar by a long
tail and states **no tail-to-body ratio**... encoding it as
`lower_wick_size >= WICK_LARGE` leaves the question where the source left it".
This is that encoding earning its argument.

**Rejected on 2026-12-10 - see [`pin-bars.md`](pin-bars.md).** A
pre-registered basket on GBPUSD, USDJPY and XAUUSD 15m, instruments the search
never saw, reads **-0.0523 R at t -5.5 on 25,328 trades** with a twin at
-0.0297, and the two exact labels read -0.0246 at t -0.5 and -0.0609 at t -3.3
on 8,208. The +0.359 became -0.0246. What follows is the candidate as it stood
before that test.

**It is a candidate, not a result.** These are the top shapes by `|t|` out of
71 buckets, so the selection is exactly the multiplicity the file was built to
control, and the defence here is only the carry columns. What it needs is a
**pre-registered basket of the pin-bar family alone** - the four or six labels
that are a small body with one large wick, named in advance - run on held-out
data and on a second instrument, with the block-1 twin and a cost stress. That
is a clean, narrow, pre-specified test and it is the obvious next thing.

## What is closed and what is open

**Closed.** Parameter tuning (nothing in the grid matters), multi-period
stacking (it hurts), composition with the five indicators (they already carry
it), and 4h (null on every arm).

**Also closed.** The pin-bar family, rejected on three untouched instruments
at t -5.5 on 25,328 trades - [`pin-bars.md`](pin-bars.md). And the naive-Bayes
arm, by the decomposition above: one clock of three at t 1.7 with both
components reading zero.

**Open.** Only the data, not a hypothesis. The terminal carries honest M15, M30
and H1 from **1999**, 27 years against the 8 these studies used - see
[`deep-4h-rerun.md`](deep-4h-rerun.md) for why the boundary is 1999 and not
the 1971 the terminal reports. Nothing in this file wants more sample, though:
every arm here is limited by the spread, and more years of 15m does not make
0.033 ATR cheaper. The clock where cost is small enough to matter is 4h and
above, and 4h is null on every arm measured.

## Reproducing

    .venv/bin/python -u research/ideas/fuzzy_grid.py
    .venv/bin/python -u research/ideas/fuzzy_grid.py models
    .venv/bin/python -u research/ideas/fuzzy_shapes.py
    .venv/bin/python -u research/ideas/nb_decompose.py
