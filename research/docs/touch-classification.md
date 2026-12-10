# Bounce or break at the touch: AUC 0.87 on the direction, 0.50 on the money

Built 2026-12-10. Code: `research/ideas/touch_model.py`, features from
`research/ideas/excursion.py`. Data: EURUSD 5m, 15m and 1h, 2018-10-23 to
2026-11-12, with the shuffled-return twin and a distance-matched placebo level
beside every arm. Spread charged at 1.756e-05.

Nothing here is in production.

## The question, and the number that posed it

[`excursion.md`](excursion.md) closed exit geometry - 42 stop-and-target pairs
indistinguishable from a shuffled market - and left one thing open with a
number on it. The same trade taken only on the touches that **did** bounce
earned +0.12 to +0.28 R at a four-bar hold with no stop, on eight of eight
blocks. That is look-ahead, and it reads as a bound: knowing which way a touch
resolves looked worth several times what the best exit geometry was worth.

So: is any of it available before the touch resolves?

## The protocol

Predict-then-learn in time order, one touch at a time, with `river` - the
protocol `research/harness/bjorgum_model.py` uses, so these AUCs sit beside
that file's. A row enters the model only once its own label was readable, and
each score comes from a model that has seen the labels resolved strictly
before that bar.

**A leak I expected and did not have.** The first version learned every label
on sight, which for a bounce is up to 48 bars early. Adding the readiness
queue changed the bounce AUCs by nothing at all - they are identical to four
decimal places - because `paths` advances to `left + 1` after each touch, so a
touch's label always resolves before the next touch begins. The episode logic
had already made the protocol honest. Recorded because it is the kind of
assumption worth checking by running it rather than by reasoning about it.

Nine features, all fixed at the close of the touch bar: the level's `prior`
resolved tests and `age`, zone `width`, the one-bar `reach` and six-bar `run`
into it, the touching bar's `body`, how far inside the band price got
(`depth`), which side the level is on (`resistance`), and `vol`, the bar's ATR
against its trailing 200-bar mean. Hour of day is deliberately absent:
`seasonality-belongs-on-q` puts that effect on the volatility clock, not on a
return, so it would need the weekday control that is its own study.

Two labels. **`bounce`** is the papers' question. **`paid`** is the desk's: did
this touch's four-bar hold make money after the spread.

## Finding 1: the direction is easy, and a market with no order in it is as good at it

Joint model, all nine features:

| clock | levels | AUC real | AUC shuffled |
| --- | --- | ---: | ---: |
| 1h | swing | 0.8804 | 0.8585 |
| 1h | origin | 0.8200 | **0.8516** |
| 15m | swing | 0.8716 | 0.8703 |
| 15m | origin | 0.8539 | **0.8693** |
| 5m | swing | 0.8673 | **0.8769** |
| 5m | origin | 0.8506 | **0.8574** |

**The shuffled market scores higher on four of six blocks.** An AUC near 0.87
on a label this desk has spent two files failing to trade is not a surprise
once that column is read: it is bar geometry, not order flow.

Where it comes from, per feature (ranges across the six blocks):

| feature | AUC real | AUC shuffled | real above shuffled |
| --- | ---: | ---: | --- |
| `depth` | 0.759-0.839 | 0.746-0.807 | 6 of 6, by 0.01-0.08 |
| `body` | 0.780-0.831 | 0.669-0.785 | 6 of 6, by 0.05-0.13 |
| `reach` | 0.693-0.790 | 0.737-0.799 | 2 of 6 |
| `run` | 0.620-0.722 | 0.594-0.701 | 5 of 6 |
| `width` | 0.555-0.632 | 0.542-0.583 | 5 of 6, by 0.01-0.07 |
| `vol` | 0.516-0.626 | 0.495-0.588 | 5 of 6 |
| `resistance` | 0.503-0.548 | 0.500-0.558 | 2 of 6 |
| `age` | 0.497-0.548 | 0.512-0.565 | **0 of 6** |
| `prior` | 0.499-0.550 | 0.514-0.562 | **0 of 6** |

`depth` and `body` carry the model, and both are measured on the **same bar**
whose forward path defines the label. A bar that closes deep inside the zone
driving into it is mechanically more likely to continue through the far edge,
so the label partly restates the entry bar's own shape. That is
`shuffled-twin-names-the-mechanical-observables` with the twin scoring 0.75 to
0.81 on `depth` by itself.

**Two things worth naming in that table.** `width`, the feature `bjorgum.md`
measured at AUC 0.7602 for the break, is the one with a clean real-over-
shuffled margin here - 5 of 6 blocks, +0.01 to +0.07 - but it is only 0.555 to
0.632, on a different detector and a different label, so that is a residue
rather than a reproduction. And `prior`, Chung and Bellotti's feature, scores
**below its own shuffled twin on all six blocks**. That is not a contradiction
of [`levels-papers.md`](levels-papers.md), where its bucket gradient did
reproduce: a four-point rate gradient spread over six buckets *is* an AUC near
0.50. The two numbers are the same fact, and the AUC is the one that says what
it is worth to a trade.

## Finding 2: a quintile with a 99% bounce rate loses money

Score the touches out of sample, take the non-overlapping subset, bucket it,
and trade each bucket at the oracle's own geometry - four bars, no stop, spread
charged. The ordering works: bounce rate by quintile is monotone in every
block, running from 0.28-0.50 in the bottom to 0.98-1.00 in the top.

The P&L does not follow it:

| clock | levels | top-quintile bounce rate | its mean R | t | oracle bound | share |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 1h | swing | 0.981 | -0.047 | -0.7 | +0.115 | -41% |
| 1h | origin | 0.992 | **-0.207** | -2.1 | +0.178 | -116% |
| 15m | swing | 0.997 | -0.046 | -1.2 | +0.277 | -17% |
| 15m | origin | 0.998 | -0.049 | -1.3 | +0.117 | -42% |
| 5m | swing | 0.991 | **-0.077** | -3.7 | +0.192 | -40% |
| 5m | origin | 0.992 | **-0.085** | -3.5 | +0.140 | -61% |

Negative on six of six, and significantly so at 5m on 6,092 and 4,714
non-overlapping trades. **The model is 99% right about the direction and loses
money.**

The mechanism is in Finding 1's own feature list. The features that predict a
bounce predict a **small** bounce: shallow `depth` and a small `body` into the
level mean price barely entered before it turned, and a touch that barely
entered has nowhere to travel. A touch that drove deep and then turned travels
far - and is also much more likely to have broken instead. So p(bounce) is
anti-correlated with the size of the bounce, and a four-bar hold earns the
size. This is `the-origin-picks-a-distance-not-a-probability` at its sharpest
so far: not a null, an inversion.

## Finding 3: the money is not predictable at all

Same features, same events, same protocol, label changed to "did this touch's
four-bar hold pay after cost":

| clock | levels | AUC real | AUC shuffled | top-quintile R | t | its share of the bound |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 1h | swing | 0.5031 | 0.4931 | +0.008 | 0.1 | 1% |
| 1h | origin | 0.5074 | 0.5059 | -0.089 | -0.9 | -9% |
| 15m | swing | 0.5017 | 0.5023 | -0.016 | -0.4 | -1% |
| 15m | origin | 0.5051 | 0.4962 | -0.047 | -1.0 | -4% |
| 5m | swing | 0.5080 | 0.5009 | -0.044 | -1.9 | -4% |
| 5m | origin | 0.5061 | 0.5012 | -0.015 | -0.6 | -1% |

**Every AUC in the whole table, across nine features and six blocks, falls
between 0.487 and 0.508** - fifty-four univariate numbers and twelve joint
ones, real and shuffled alike. The `paid` model does not even sort bounces:
its quintiles run 0.771, 0.758, 0.803, 0.739, 0.671.

The bound for this label is +1.025 to +1.098 R, with t from 21 to 90, because
selecting on the sign of the outcome is a far stronger piece of look-ahead
than selecting on the bounce. Nothing reaches 1% of it.

## What this closes, and the methodological residue

**Closed.** Bounce-or-break at the touch, as a route to money on this desk's
level detectors. The direction is predictable and worth negative R; the money
is not predictable. Two labels, nine features, three clocks, two level
sources, a shuffled arm and a placebo arm on every row.

**An oracle bound computed on a label is not a target for a model of that
label.** The +0.12 to +0.28 R that `excursion.md` reported, and that this file
set out to chase, averages the big bounces together with the small ones. A
classifier that finds bounces finds the small ones preferentially, so it moves
*away* from that average rather than toward it. The bound that a money model
should be measured against is the one computed on the money, which is +1.03 R
here - and stating it that way makes it obvious nobody was ever going to reach
it. In future, the bound and the model must share a label, or the bound is
decoration.

**`fit-on-the-edge-not-the-score` has a much sharper instance now.** It was
recorded from a model that won on AUC 0.604 and lost on edge, +0.002 against
+0.019. Here the same features on the same events give AUC 0.87 on one label
and 0.50 on the other, and the 0.87 is the one that loses.

## Reproducing

    .venv/bin/python -u research/ideas/touch_model.py

About twenty minutes: three clocks, two catalogues, two labels, ten feature
sets each.
