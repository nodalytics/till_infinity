# Planned: the 50/200 EMA stack on Deriv synthetics

Logged 2026-12-09, from a claim worth testing rather than accepting. Depends on
the instruments in [`../docs/ema-filters.md`](../docs/ema-filters.md).

## The claim

That the 50/200 EMA stack suits Deriv synthetics better than EURUSD:

- **Volatility indices** (V10/V25/V50/V75/V100 and the 1s variants) - "best
  fit": they run 24/7 with no weekend gaps and no news spikes, so 4H trends run
  for weeks cleanly and the 50 EMA is a reliable pullback reference.
- **Step Index** - works "with tight stops": fixed 0.1 increments with equal
  probability, cleanly respecting dynamic support at the 50 EMA during
  directional runs, with frequent EMA tangles in flat ranges.

## Why this is the best possible place to test it, and the prediction

**The generator is known.** That is what makes synthetics the desk's strongest
structure control (`deriv-synthetics-are-real-markets`), and it cuts both ways
here: a volatility index is a driftless diffusion, and Step Index is explicitly
a symmetric walk in fixed increments with equal probability.

**A driftless process cannot pay a trend-following rule in expectation.** So
the prediction is pre-registered and sharp:

> On V-indices and Step Index the 50/200 stack has **zero** expected edge before
> cost and a **negative** one after it. Any positive result is path luck, a
> measurement fault, or a cost model that is too kind.

This is worth running precisely *because* it should fail. The 4h EURUSD work
already produced three arms that looked like progress and none beat a matched
coin; a venue where the null is known **analytically** rather than estimated
turns "we could not find an edge" into "there is no edge to find", and any
apparent edge becomes a bug report against the harness rather than a result.

## The part of the claim that may still be true

The claim conflates two things, and only one of them is about expectancy:

1. **Expectancy** - refuted a priori above, if the generators are as described.
2. **Tradability** - that a 24/7 instrument with no gaps and no news produces
   *smoother* paths, so the same nominal edge survives more of the cost and the
   stops behave. That is a statement about variance and cost, not about mean,
   and it is not refuted by the above.

(2) is the interesting half and the one to measure: **cost per unit of realised
trend**, and the breach rate of a stop placed at the 50 EMA. A cleaner path can
make a zero-expectancy rule *cheaper to run* without making it profitable, and
that distinction has to be kept or the result will read as a contradiction.

## What to run

1. Confirm the generators from Deriv's own published specifications before
   leaning on the prediction. The 1s variants differ in tick rate, not drift,
   but this must be checked rather than assumed.
2. The `filters.py` battery unchanged, on V25/V75/V100 and Step Index at 4h,
   with EMA 10/20 **and** 50/200. Report `lift` with its permutation null and
   size separation side by side.
3. The matched coin at each arm's keep rate, several seeds. Non-negotiable.
4. **A placebo pair** of two Deriv volatility indices
   (`carry-an-independent-placebo-pair`), which has caught two leaks in a run
   before.
5. Cost from the real Deriv spread, not EURUSD's. Exotic spreads can be a
   whole bar range (`exotic-spreads-are-a-whole-bar-range`), and the cost model
   is where a synthetic result is most likely to flatter itself.
6. Trade counts first. 50/200 on 4h gave 64 bets in eight years on EURUSD; if a
   synthetic's history is shorter, the 50/200 arm may not be measurable at all
   and should be reported as such rather than ranked.

## Cautions carried in

- **Synthetics are a poor tail control** - kurtosis 3.19 against 20.07 for the
  traded book. A stop study transfers badly from here to the real desk.
- **A control is only for a named property.** Boom/Crash gained more than any
  traded class, so "synthetic" is not one thing and the family must be named.
- The FX store has no crosses, so the triangle positive control cannot run
  here; `Range_Break` and `Drift_Switch` are the available planted arms.
