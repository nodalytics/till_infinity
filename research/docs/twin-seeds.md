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

## Result

Pending the 40-seed run. The two-seed smoke read put the real level above both
draws and the real slope below both, but two draws measure nothing and are
recorded here only to say what was seen before the full run - not as a result.

## Reproducing

    TILL_SEEDS=40 .venv/bin/python -u research/ideas/twin_seeds.py

About a minute a seed on 692,632 bars.
