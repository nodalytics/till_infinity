# One twin draw was being read as the null's value

Pre-registered 2026-12-11, before the 40-seed run finished. Code:
`research/ideas/twin_seeds.py`. Data: EURUSD 15m from
`~/till-data/deep-eurusd-15m`, 692,632 bars, 1999-01-04 to 2026-12-10.

Nothing here is in production.

## The defect

Every levels and fuzzy study on this desk, up to and including
[`deep-15m-rerun.md`](deep-15m-rerun.md), compared the real series to **one**
shuffled catalogue, built at `SEED = 20261210`. The comparisons were then read
as though the twin's number were the null's *value*:

> real 0.788 against shuffled 0.774, gap +0.014

That is one draw from the null, with its own sampling error, and nothing in
any of those runs measured it. Two consequences, in opposite directions:

* **A gap can be called real when it is one unlucky draw.** Nothing stops a
  single twin from landing low.
* **A gap can be called zero when it is not.** This is the one that bit.
  [`deep-15m-rerun.md`](deep-15m-rerun.md) reported the real-minus-twin gap as
  "flat at +0.006 to +0.014 in every bucket" and concluded the Chung and
  Bellotti gradient is volatility clustering. The conclusion about the
  *gradient* does not depend on the seed - the twin's slope matched the
  market's - but the gap was **positive in all seven buckets**, and a uniform
  level premium is a smaller, different claim that no run had tested, because
  a flat gap was read as no gap.

`match-the-statistic-to-the-mechanism` had already noticed the adjacent
symptom - identical control rows across arms mean a shared seed - without the
general case being drawn.

## What is measured

Forty seeds of the same multiplicative block shuffle `deep_eurusd.py` builds,
in memory, on the same 15m swing detector `levels_papers.py` uses, so the arms
differ only in the seed (`null-structure-claims-on-the-same-detector`).

Two statistics, pre-registered, because they are two hypotheses:

| statistic | definition | whose claim |
| --- | --- | --- |
| slope | last prior-test bucket's bounce rate minus the first's | Chung and Bellotti: the rate rises with prior tests |
| level | the mean bounce rate across the seven buckets | a uniform premium, with no gradient - untested until now |

Reported as the real value's percentile in the forty twin draws,
`(above + 1) / (n + 1)`, and as a z against the twin spread. **Pass is p <
0.05 on a statistic named before the run**; nothing else in this file is a
result.

## The control this file needs on itself

A block-shuffled twin has 23,088 artificial joins at 692,632 bars and a block
of 30, and **the joins are at every 30th bar exactly**, because `block_shuffle`
concatenates equal-length chunks in order. A 60-bar swing window straddling a
join spans two unrelated volatility regimes, which mis-sizes the detector's
gamma and would depress the twin's bounce rate **uniformly** - manufacturing
precisely the level premium being tested for.

So the twin's bounce rate within four bars of a boundary is printed against
the rest, with the real series' identical split as the placebo: the real
series has no boundaries, so its split must show nothing. **If the twin's
deficit sits at the joins, a level premium is the shuffle's artefact.** This
is `shuffled-twin-names-the-mechanical-observables` applied to the twin
itself, and it is the reason a positive result here would still not be a
finding.

## Result: both statistics null, and the published reasoning was luckier than it was sound

Forty seeds, 692,632 bars:

| statistic | real | twin mean | twin sd | z | p |
| --- | ---: | ---: | ---: | ---: | ---: |
| slope | +0.0728 | +0.0759 | 0.0082 | -0.37 | 0.683 |
| level | +0.8224 | +0.8197 | 0.0049 | +0.55 | 0.317 |

**The gradient is fully reproduced by the twin** - the real slope is *below*
the twin's mean - which confirms
[`deep-15m-rerun.md`](deep-15m-rerun.md) with a standard error attached for
the first time. **And the uniform level premium is null too**, at +0.0027
against a twin sd of 0.0049, so the smaller claim that was never tested does
not survive either.

**The twin sd is the number that matters: 0.0082 on the slope.** The gap this
desk was reading - "+0.006 to +0.014, flat in every bucket" - is inside one
standard error of zero, and with a single draw there was no way to know that.
The conclusion was right; the reasoning behind it had no error bar.

The seven-of-seven positive gaps collapse once the twin can vary:

| prior tests | gap to twin mean | twin sd | twin draws >= real |
| ---: | ---: | ---: | ---: |
| 0 | +0.0092 | 0.0056 | 3/40 |
| 1 | -0.0015 | 0.0053 | 22/40 |
| 2 | +0.0050 | 0.0053 | 7/40 |
| 3 | +0.0008 | 0.0054 | 19/40 |
| 4 | +0.0082 | 0.0078 | 7/40 |
| 5 | -0.0090 | 0.0119 | 29/40 |
| 6-50 | +0.0061 | 0.0081 | 12/40 |

Two of the seven gaps are **negative**, and no bucket has zero twin draws
reaching the real rate - against seven of seven at two seeds. The twin's level
statistic ranges from **0.8085 to 0.8291** across the forty draws, and the real
0.8224 sits inside it at about the 68th percentile.

**The two-seed smoke read is the lesson, and it is why it is recorded.** Seeds
0 and 1 returned levels of 0.8144 and 0.8085 - the second is -2.3 sd on the
full distribution - so the real value looked exceptional at z +2.61 and seven
of seven buckets looked unbeaten. Both readings were two unlucky draws. A twin
is not a number; **two twins are not a distribution either**.

### The join control fired, and it did not matter here

| arm | near a block join | far from one | near - far |
| --- | ---: | ---: | ---: |
| real (placebo - has no joins) | 0.8019 | 0.7997 | +0.0022 |
| twin | 0.7917 | 0.7956 | **-0.0038 +- 0.0032** |

**The twin really is more break-prone within four bars of its own block
boundaries**, by about 0.4 points, 1.2 twin sd - the predicted direction,
because a 60-bar swing window straddling a join spans two unrelated
volatility regimes and mis-sizes gamma. The real series' split shows +0.0022,
i.e. nothing, as a placebo should.

It manufactured no finding here, because the level comparison came out null
anyway. But it is a measured property of this desk's block twins and it
biases every level statistic measured against one **in the direction of a
false positive**, so a real effect of a few tenths of a point measured this
way is not safe. At a block of 30 the joins are 1 bar in 30, so the bias on a
pooled statistic is roughly a thirtieth of 0.4 points - but it concentrates in
any statistic that weights the joins more, and a shorter block weights them
more.

## Reproducing

    TILL_SEEDS=40 .venv/bin/python -u research/ideas/twin_seeds.py

About a minute a seed on 692,632 bars.
