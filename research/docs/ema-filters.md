# Filters on an EMA crossover: what separates, and what only trades less

Measured 2026-12-09 on EURUSD, 2018-10-23 to 2026-11-12, from a catalogue of
600,000 5m bars aggregated to 15m/1h/4h. Code: `research/ideas/filters.py`,
`research/ideas/ema_stack.py`, `research/ideas/ema_rls.py`.

A rule and its filters are different objects, and a rule that loses can be
rescued by a filter only if the filter **separates** winners from losers. The
whole point of this page is that most of what looks like a rescue is not one.

## The instrument, and why PnL is the wrong one

At 545 trades over eight years one trade moves the PnL more than the whole
effect, so PnL cannot rank thirteen filters. Separation can:

    keep_win  = share of profitable base trades the filter keeps
    keep_lose = share of losing base trades the filter keeps
    lift      = keep_win - keep_lose

**A coin keeps winners and losers at the same rate, so its lift is zero
whatever its keep rate.** That is what makes `lift` the only number a filter
cannot buy by trading less. `p` comes from reshuffling the filter's own mask
across trades 2,000 times, which holds its keep rate exactly and destroys only
its alignment with outcomes.

A working target, from the desk's own rule of thumb: cut 30-50% of losers while
keeping 70%+ of winners. **Cutting 80% of everything is fitting noise.**

## Finding 1: the macro trend filter is the best of thirteen, and does not survive correction

EURUSD 4h, EMA 10/20. Base: 545 trades, 167 winners, sum R -1.0 after cost.

| filter | kept | rate | keepW | keepL | lift | p | sum R |
|---|---|---|---|---|---|---|---|
| macro bias (price vs 200) | 281 | 0.52 | 0.57 | 0.49 | **+0.085** | **0.039** | +23.2 |
| macro + aligned | 82 | 0.15 | 0.19 | 0.13 | +0.059 | 0.052 | +13.9 |
| slopes aligned (50 and 200) | 180 | 0.33 | 0.37 | 0.31 | +0.050 | 0.128 | +9.1 |
| extended from 50 (>1 atr) | 213 | 0.39 | 0.42 | 0.38 | +0.041 | 0.211 | -26.4 |
| london/ny hours (12-17) | 223 | 0.41 | 0.43 | 0.40 | +0.032 | 0.268 | -20.8 |
| no imminent turn (abs t > 5) | 505 | 0.93 | 0.94 | 0.92 | +0.019 | 0.265 | +7.6 |
| vol in middle band (20-80) | 294 | 0.54 | 0.55 | 0.53 | +0.017 | 0.398 | +3.8 |
| fit quality r2 > 0.7 | 120 | 0.22 | 0.22 | 0.22 | +0.002 | 0.503 | -38.5 |
| macro slope (200 rising with) | 222 | 0.41 | 0.41 | 0.41 | -0.000 | 0.541 | -24.5 |
| vol high (>60 pct) | 233 | 0.43 | 0.41 | 0.43 | -0.021 | 0.713 | -8.2 |
| fit quality r2 > 0.5 | 247 | 0.45 | 0.44 | 0.46 | -0.023 | 0.726 | -17.4 |
| vol low (<40 pct) | 205 | 0.38 | 0.36 | 0.38 | -0.024 | 0.724 | -16.8 |
| pullback near 50 (<1 atr) | 332 | 0.61 | 0.58 | 0.62 | -0.041 | 0.847 | +25.4 |

**Thirteen filters were tested, so a single p of 0.039 is what chance
produces.** The expected count below 0.05 is about 0.65 and the corrected
threshold is 0.0038. Macro bias also misses the working target: it keeps 57% of
winners, not 70%, while cutting barely half the losers.

The volatility band, the session window, the fit quality and the turn are all
flat or negative. `r2 > 0.7` is the clearest null on the page: it keeps winners
and losers at exactly the same 0.22 and loses 38.5 R. **A well-described trend
is not a profitable one.**

## Finding 2: count separation and size separation disagree

`pullback near 50` has the **worst** lift of the thirteen, -0.041, and the
**best** sum R, +25.4. It keeps proportionally more losers than winners, and
makes money because the winners it keeps are larger.

So the 30/70 rule of thumb, which counts trades, can reject the one filter that
pays. A filter study needs both instruments:

- **count separation** (`lift`) - cannot be bought by trading less, and is what
  a permutation null is cheap to compute for.
- **size separation** - whether kept winners are bigger, which is what a
  trend-following book actually lives on.

Neither alone is sufficient, and where they disagree the disagreement is the
finding. Reporting only `lift` would have thrown away `pullback near 50`;
reporting only sum R would have promoted it on four trades' worth of tail.

## Finding 3: at 50/200 nothing is measurable

Same clock, EMA 50/200. Base: 64 trades, 24 winners, sum R +44.3.

No filter reaches p < 0.24. The best lift, `no imminent turn` at +0.083, keeps
58 of 64 trades. `macro bias` keeps 63 of 64, because at a 50/200 crossing
price is essentially always on the new side of the 200 EMA - **the filter and
the signal are the same event**, which is why it cannot separate anything.

The raw 50/200 arm looked like the best cell in the whole sweep at +10.7% to
+14.4%, and its alignment filter cost 7.4 points by removing *two* trades. At
64 crossings in eight years, one trade moves the answer by more than the
effect under test. This is below the verifiable floor and should not be ranked
against the 10/20 results at all.

## Finding 4: a learned selector is a coin that trades less

`ema_stack.py` learns `E[R | features]` by multivariate RLS with a forgetting
factor over six stack readings, scoring **the completed trade** in R rather
than a fixed-horizon return, and takes a bet only when the prediction clears
the round-trip spread.

EURUSD 4h, EMA 10/20:

| arm | positions | PnL% | win |
|---|---|---|---|
| raw | 558 | -8.39 | 0.306 |
| aligned | 182 | -1.45 | 0.341 |
| learned | 81 | +1.44 | 0.333 |
| curve (learned + fitted-curve readings) | 87 | +1.14 | 0.356 |

The progression looks like a working filter chain. It is not. Refusing aligned
candidates **at random** at the same keep rate, over eight seeds:

| arm | positions | PnL% |
|---|---|---|
| learned | 81 | +1.44 |
| coin, 8 seeds | 67-82 | mean **-1.33**, sd 5.58, range -9.68 to +5.04 |

+1.44 sits half a standard deviation inside the coin distribution. **The
learned selector is indistinguishable from refusing the same fraction of trades
at random**, which is `strategy-rotation-is-not-timeable` on a new rule. The
80%-cut rule of thumb flagged it independently: 558 to 81 is an 85% cut.

Adding the fitted-curve readings (slope, bend, r2, turn) made it slightly
*worse*, +1.14 against +1.44. The curve indicator does not improve signal
selection here.

## Finding 5: learning on a fixed horizon raises the win rate and destroys the money, 9 of 9

The first attempt (`ema_rls.py`, `mode="horizon"`) learned
`forward return over 12 bars ~= gain * (fast - slow) / atr` and traded when the
prediction cleared the spread.

| cell | raw % | rls % | raw win | rls win |
|---|---|---|---|---|
| 15m 10/20 | -61.22 | -80.17 | 0.274 | 0.533 |
| 15m 20/50 | -29.06 | -57.74 | 0.289 | 0.525 |
| 15m 50/200 | +0.19 | -27.54 | 0.295 | 0.453 |
| 1h 10/20 | -17.17 | -53.01 | 0.291 | 0.513 |
| 1h 20/50 | +3.17 | -32.35 | 0.315 | 0.503 |
| 1h 50/200 | -14.98 | -62.20 | 0.260 | 0.446 |
| 4h 10/20 | -8.36 | -34.88 | 0.306 | 0.531 |
| 4h 20/50 | -14.25 | -63.08 | 0.279 | 0.493 |
| 4h 50/200 | +10.21 | -36.33 | 0.369 | 0.341 |

**Nine of nine worse, and in seven of nine the win rate rose sharply.** Least
squares on a fixed-horizon return fits the conditional mean, which rewards
being right *often*; a crossover earns by being right *big*. Flattening
whenever the next twelve bars look unpromising banks small winners and cuts the
tail the rule lives on. This is `fit-on-the-edge-not-the-score` in a new place:
a better-calibrated predictor made a strictly worse trader, every time.

A second attempt gated on `gain * (fast - slow) / atr` at entry and traded
**once** in eight years, because at a crossing `fast ~= slow` makes that
feature zero by construction. The gap at the moment it closes carries no size.

## Finding 6: the shuffled control beats the real market on every slow clock

Same grid, run on EURUSD with the order of its returns destroyed - same levels,
same return distribution, same spread, no sequence.

| cell | real % | shuffled % |
|---|---|---|
| 5m 10/20 | -158.40 | -80.52 |
| 15m 50/200 | +0.19 | +14.82 |
| 1h 10/20 | -15.93 | +10.40 |
| 1h 20/50 | +4.16 | +15.05 |
| 1h 50/200 | -13.92 | +32.80 |
| 4h 10/20 | -7.31 | +27.54 |
| 4h 20/50 | -13.19 | +29.58 |
| 4h 50/200 | +14.36 | +34.17 |

Every 1h and 4h cell does **better** shuffled. The best real cell, +14.36%,
underperforms its own structureless twin at +34.17%. Whatever a trend-following
crossover earns on EURUSD at these clocks, destroying the sequence earns more.

This is one shuffle seed, so it is one draw and the honest claim is the weaker
one: **the real result is not outside what a structureless path produces.**
More seeds would turn this into a distribution and should be run before the
stronger claim is made.

## What to carry forward

1. **Always run the matched coin.** Any selector that trades less must beat
   random refusal at its own keep rate, over several seeds. Three separate
   arms here looked like progress and none cleared it.
2. **Count both ways.** `lift` for separation that cannot be bought, sum R for
   the tail. Where they disagree, that is the result.
3. **Correct for the battery.** Thirteen filters buy one p of 0.04 for free.
4. **Score the trade, not a fixed horizon**, whenever the rule's payoff is
   asymmetric - and check the feature is not zero at the moment of decision.
5. **A trade count below a few hundred is not a filter laboratory.** 50/200 on
   4h gives 64 bets in eight years.

## Open

- More shuffle seeds, for Finding 6.
- Size-separation with its own permutation null, as a first-class instrument
  beside `lift`.
- The filters above are single gates. Pairs were not swept, deliberately: a
  13-filter battery already costs a correction, and pairs would cost 78.
- `research/planned/meta-labelling.md` is the same problem in its literature's
  terms; these results are its first measurement on this desk.
