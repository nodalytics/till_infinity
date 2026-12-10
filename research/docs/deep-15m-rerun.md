# 27.7 years of 15m: the one surviving level finding was a volatility artefact

Run 2026-12-10. Code: `research/ideas/deep_eurusd.py` (the pull and the
catalogue), `research/ideas/levels_papers.py`, `research/ideas/excursion.py`,
`research/ideas/levels_fuzzy.py`. Data: EURUSD 15m from
`~/till-data/deep-eurusd-15m`, **692,632 bars, 1999-01-04 to 2026-12-10**,
against the 200,346 bars (2018-10-23 onward) every 15m arm on this desk had
used. 3.5 times the sample.

Cost pinned from the environment at 1.756e-05 so it matches the shorter
catalogue exactly; at five decimals the spread quantises to 2e-05 in price
either way.

Nothing here is in production.

## The pull, and where the data really starts

699,793 M15 bars came off the live terminal in 35 paged requests of 20,000. Of
those, **692,632 are at or after 1999**, and the density says why that is the
cut: about **258 bars a year before 1999** - a daily series wearing a 15m
label - and about **24,800 a year after it**. The terminal reports its oldest
M15 bar as 1971-01-03 at a price of 0.53690, which is both a pre-euro
reconstruction and the same bar it reports for M30, H1, H4, D1 and W1. See
`the-oldest-bar-is-not-where-the-data-starts`.

## Finding 1: Chung and Bellotti's gradient is volatility clustering

This was the one surviving positive result of the whole levels line.
[`levels-papers.md`](levels-papers.md) reported the bounce rate rising
monotonically with a level's prior tests at 5m and 15m **while the shuffled
twin fell**, so the gap widened from -6 points to +4. That widening was the
entire evidence the effect was structural.

On 3.5 times the sample, with a twin that preserves volatility clustering:

| prior tests | n real | real | shuffled | gap |
| ---: | ---: | ---: | ---: | ---: |
| 0 | 45,188 | 0.788 | 0.774 | +0.014 |
| 1 | 20,907 | 0.794 | 0.789 | +0.006 |
| 2 | 10,618 | 0.815 | 0.804 | +0.011 |
| 3 | 5,886 | 0.824 | 0.812 | +0.011 |
| 4 | 3,359 | 0.842 | 0.832 | +0.010 |
| 5 | 1,992 | 0.832 | 0.826 | +0.006 |
| 6-50 | 3,061 | 0.861 | 0.852 | +0.009 |

**The real rate still rises, 0.788 to 0.861 on 45,188 first touches. The
shuffled rate rises with it, 0.774 to 0.852, and the gap is flat at +0.006 to
+0.014 in every bucket.** It does not widen.

**The difference between the two runs is the twin, and that is my error from
this morning.** The earlier run used `ema-eurusd-shuffled`, a full
returns-shuffle: its absolute-return autocorrelation is **+0.0008 against the
real series' +0.0426**, so it has no volatility clustering at any lag. The
deep twin is a 30-bar block shuffle of whole bars: **+0.262 against +0.270 at
lag 1**, preserved, and -0.003 against +0.058 at lag 60, destroyed.

That distinction is exactly the mechanism in question. The mechanical
alternative to the paper is "a level accumulates tests during quiet,
range-bound stretches, and quiet stretches bounce more" - which *is*
volatility clustering. A twin that destroys clustering cannot control for it.
A twin that keeps it reproduces the entire gradient.

So the relation is real as a description and mechanical as an explanation, and
the earlier reproduction was measured against a control too weak to tell the
difference.

**This does not contradict
`a-block-shuffle-needs-blocks-no-longer-than-the-horizon`.** That rule was
established on a *forward-return* test over 1 to 4 bars, where a 30-bar block
keeps 87% of the pairs and the twin reproduces the thing under test. Here the
question spans a level's whole life - hundreds of bars - so a long block
destroys the ordering that matters while keeping the clustering that the rival
explanation lives in. Both facts hold. **The block length follows the
question, and getting it wrong in either direction produces a twin that
answers a different one.**

## Finding 2: Osler still refuted, now on 27.7 years

| arm | touches | p(bounce) |
| --- | ---: | ---: |
| round grid, real | 126,082 | **0.636** |
| off-grid placebo, real | 138,142 | **0.652** |
| round grid, shuffled | 141,454 | 0.646 |
| off-grid placebo, shuffled | 141,513 | 0.647 |

Round numbers bounce **1.6 points less** than the off-grid midpoint, the same
direction and nearly the same size as the -2.0 measured on eight years, and
the shuffled arm has the two grids identical to the third decimal - so the
detector carries no round-number bias and the gap is a property of the series.
Osler's prediction was +4.6 points the other way.

Every fade loses: -0.043 to -0.083 mean R at t of -8 to -21 across all eight
level definitions.

## Finding 3: the fresh transition zone is null on the deep sample too

The desk's own freshness idea, on merged origin zones with the target swept:

| target | breakeven win | measured win | mean R | t |
| ---: | ---: | ---: | ---: | ---: |
| 0.50 | 0.667 | 0.669 | -0.016 | -0.4 |
| 0.75 | 0.571 | 0.559 | -0.041 | -0.8 |
| 1.00 | 0.500 | 0.493 | -0.034 | -0.6 |
| 1.50 | 0.400 | 0.374 | -0.084 | -1.1 |
| 2.00 | 0.333 | 0.327 | -0.038 | -0.4 |

**The win rate equals `1 / (1 + target)` at every target**, which is
`a-fade-win-rate-is-structural` once more: the geometry sets the win rate and
the zone contributes nothing to it.

## Finding 4: the exit surface matches its twin, and sits on the arithmetic null

42 stop-and-target pairs on 15m swing touches, 7,523 non-overlapping trades:

* **surface average: real -0.044 R, shuffled -0.043 R.** Indistinguishable.
* best real cell -0.013 at t -1.1; best shuffled cell **+0.026 at t +1.0**.
* P(target first) minus `stop / (stop + target)`, for stops of one ATR and
  wider: between **-0.012 and +0.008** in every cell.

That last line is the strongest form of the test, and it is the one
[`excursion.md`](excursion.md) could not make because it only compared two
measurements. The tight corner reads -0.201 at 0.25/0.25, which is the
within-bar tie rule and not a measurement
(`a-sub-atr-barrier-measures-the-tie-rule`).

## Finding 5: a fuzzy shape at a level is definitional, and the worst row on the page

`levels_fuzzy.py`, the crossing neither line had made: does a pin bar
*rejecting* a level behave differently from the average touch? The long wick
pierces the level, the small body closes back out. The wrong-way row is the
same grading with the wick on the other side, in the same zones.

15m swing, 692,632 bars:

| arm | n | p(bounce) | fade R | t | held R | t |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| every touch | 91,011 | 0.800 | -0.043 | -9.2 | -0.027 | -5.5 |
| **rejection (wick into)** | 7,620 | **0.970** | **-0.075** | **-4.6** | -0.054 | -3.1 |
| wrong way (wick away) | 1,498 | 0.896 | -0.035 | -0.9 | +0.017 | 0.5 |
| neither | 81,893 | 0.783 | -0.041 | -8.1 | -0.026 | -4.9 |

4h swing, real against twin:

| arm | real p(bounce) | twin p(bounce) |
| --- | ---: | ---: |
| every touch | 0.784 | 0.759 |
| rejection | **0.970** | **0.960** |
| wrong way | 0.933 | 0.841 |

**The twin reproduces the rejection lift almost exactly, 0.960 against 0.970.**
It is definitional: a small-body bar whose long wick pierces the zone and whose
body closes back out of it has, by construction, already left the zone the way
it came - which is most of what "bounced" means.
`shuffled-twin-names-the-mechanical-observables` is the note.

And the P&L inverts, hard. The 0.970 row is the **worst** fade on the page at
-0.075 and t -4.6, worse than the 0.800 base. The wrong-way row, bouncing
0.896, loses least. This is `touch-classification.md`'s inversion with a
mechanism attached: the shape that guarantees a bounce guarantees a *small*
one, because the bar has already done the moving before the trade is entered.

## What the extra 492,000 bars bought

One correction, three confirmations and one closed conjunction - and every one
of them moved toward the null:

* the prior-test gradient went from "structural" to "volatility clustering",
* Osler stayed refuted at 27.7 years,
* the fresh zone stayed null with its win rate pinned to its geometry,
* the exit surface stayed null and is now pinned to the arithmetic benchmark,
* and the levels-by-fuzzy conjunction turned out definitional.

**The levels line now has no surviving positive result.** Nothing in it was
limited by sample.

## Reproducing

    TILL_CATALOGUE=$HOME/till-data/deep-eurusd-15m \
    TILL_SHUFFLED=$HOME/till-data/deep-eurusd-15m-shuffled \
    TILL_CLOCKS=15m TILL_COST=1.756e-05 \
      .venv/bin/python -u research/ideas/levels_papers.py

    .venv/bin/python -u research/ideas/levels_fuzzy.py
