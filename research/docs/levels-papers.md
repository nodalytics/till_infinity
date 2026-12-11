# Two papers on levels, one framework, and what the controls did to them

Built 2026-12-09. Code: `research/ideas/levels_papers.py`. Data: EURUSD 5m,
15m, 1h and 4h from `~/till-data/ema-eurusd`, 2018-10-23 to 2026-11-12, with
the shuffled-return twin at `~/till-data/ema-eurusd-shuffled`. Spread charged
at the measured median relative spread, 1.756e-05.

Nothing here is in production.

## The papers

**Osler, *Currency Orders and Exchange Rate Dynamics*, FRBNY Staff Report 125
(2001).** The complete conditional order book of one large FX dealing bank,
1999-09-01 to 2000-04-11: 9,667 stop-loss and take-profit orders, 43%
dollar-yen, 33% euro-dollar, 24% dollar-sterling, average size $5.8m. Two
claims, with a stated mechanism for each:

1. **Take-profit orders cluster *at* round numbers and reverse price**, so
   round numbers act as partially reflecting barriers. Measured on actual
   rates: a bounce frequency **4.6 percentage points** higher at round numbers
   than at arbitrary ones.
2. **Stop-loss orders cluster *just beyond* round numbers** - a stop-loss buy
   at 1.6605 rather than 1.6600 - and intensify a move, so a rate that crosses
   a round number should trend. Measured on actual rates: a post-break move
   **0.0014% larger** than after an arbitrary level, against a base of
   **0.0063%** at 30 minutes.

Her round numbers are four-decimal quotes ending in 00 or 50, which on EURUSD
is the 0.0050 grid, and a "hit" is price coming within **0.01%** of the level.

**Chung and Bellotti, arXiv 2101.07410.** 2018 one-minute EURUSD, LLOY and
Brent; 372,607 EURUSD observations. A level is a rolling window's min or max
widened to a zone of half-width gamma, gamma being the mean absolute one-bar
price change; discovery freezes while price is inside the zone. The claim is
that **p(bounce) rises with the number of prior bounces**, and decays with
time since the last one. Their control is a shuffled-returns series compared
through a permutation statistic; they have **no random-level control**.

## The third level source, which is the desk's own

**origin** - where price *transitioned* from one area to another. A
displacement candle, a body over 1.5 ATR, marks the move; the zone is the last
candle before it that went the other way, which is the area the move departed
from. "Fresh" means price has not come back yet.

## One outcome definition for all three

Chung and Bellotti's, because without a shared one "round numbers bounce more"
and "a tested level bounces more" are measured on different events. Price
enters the zone from one side; a **bounce** leaves the same side without the
far edge being reached, a **break** leaves through the far edge, and a touch
that resolves as neither within 48 bars is dropped rather than counted as
either. A run of bars inside the zone is one touch, not one per bar.

Beside every bounce rate, the same touch is **priced as a fade**: enter the bar
after the touch, never at the close that produced it, stop one ATR, target a
sweep of 0.5 to 2.0 ATR, spread charged. A bounce rate is not an edge until a
distance is named.

## The controls

1. **A shuffled market** - the same code on shuffled returns, same
   distribution, no order.
2. **A placebo level at a matched distance** - for the round grid, the
   off-grid midpoint, which is Osler's own "arbitrary number"; for the others,
   the real zone mirrored through the current price, so the width and the
   distance are identical and nothing else is carried over.
3. **The priced fade**, above.

## Finding 1: Osler's round numbers do not reproduce, and the sign is reversed

p(bounce), round grid against the off-grid midpoint:

| clock | round | off-grid placebo | difference | Osler |
| --- | ---: | ---: | ---: | ---: |
| 4h | 0.551 | 0.569 | **-1.8 pp** | +4.6 pp |
| 1h | 0.577 | 0.603 | **-2.6 pp** | +4.6 pp |
| 15m | 0.619 | 0.639 | **-2.0 pp** | +4.6 pp |
| 5m | 0.660 | 0.681 | **-2.1 pp** | +4.6 pp |

Consistent on four clocks, on 24,000 to 46,000 touches a clock, and the wrong
way round. **The detector has no round-number bias of its own**: in the
shuffled market the two grids are identical to the third decimal - 0.803
against 0.804 at 5m, 0.699 against 0.698 at 15m - so the two-point gap is a
property of the real series. Real EURUSD breaks *through* round numbers
slightly more often than through levels placed between them, which is the
opposite of a partially reflecting barrier.

Prediction 2 is absent too. The move in the two bars after a break, in ATR:

| clock | round | off-grid placebo |
| --- | ---: | ---: |
| 4h | -0.002 | -0.020 |
| 1h | -0.015 | -0.010 |
| 15m | -0.026 | -0.021 |
| 5m | -0.037 | -0.040 |

No difference between round and arbitrary anywhere, and the absolute
continuation is negative on the faster clocks - price gives some of the break
back rather than extending.

**Two things to say before calling this a refutation of the paper.** Her data
is a 1999-2000 dealer order book at a 30-minute horizon; this is 2018-2026 bar
data on four coarser clocks, and the market in between acquired a fifth decimal
and electronic execution, so the grid that mattered then may not be the grid
that matters now. And her own effect size on actual rates - +0.0014% on a
EURUSD near 1.10 - is **0.15 pips**, about a seventh of this desk's measured
spread. Even reproduced exactly, prediction 2 could not be traded.

## Finding 2: the level's identity is the measurement

The first version of this file keyed a swing level by its price rounded to its
own zone width. That is wrong in the one way that matters: two different
extremes at a similar price collide, so a level's "first test" can be the fifth
test of a different level. Measured that way, p(bounce) was flat to falling
with prior tests on every clock, and the conclusion drafted from it was that
Chung and Bellotti do not reproduce.

Re-keyed on **the bar that set the extreme** - a genuine identity, the same
pivot being the same level for as long as the window contains it - the same
code on the same data gives the opposite answer. It is recorded here because
the error is not interesting and the shape of it is: a level study is a study
of a key, and a weak key reverses the finding without changing a single number
in the outcome definition.

## Finding 3: Chung and Bellotti reproduce on EURUSD, with the shuffled control

> **Corrected 2026-12-10 - see [`deep-15m-rerun.md`](deep-15m-rerun.md).** On
> 3.5 times the sample, with a twin that preserves volatility clustering, the
> real rate still rises (0.788 to 0.861) **and so does the twin's** (0.774 to
> 0.852), with the gap flat at +0.006 to +0.014 in every bucket instead of
> widening. The twin used below is a full returns-shuffle whose absolute-return
> autocorrelation is +0.0008 against the real series' +0.0426 - it has no
> volatility clustering, which is the rival explanation, so it could not
> control for it. The relation is real as a description and mechanical as an
> explanation. What follows is the measurement as it stood.

Keyed on the pivot bar, p(bounce) by prior tests of the same level, real
beside the shuffled twin:

**5m** (37,396 touches at the first test, falling to 1,245 at the sixth)

| prior tests | real | shuffled | gap |
| ---: | ---: | ---: | ---: |
| 0 | 0.763 | 0.827 | -0.064 |
| 1 | 0.770 | 0.816 | -0.047 |
| 2 | 0.783 | 0.802 | -0.019 |
| 3 | 0.797 | 0.800 | -0.003 |
| 4 | 0.797 | 0.799 | -0.002 |
| 5 | 0.804 | 0.757 | **+0.047** |

**15m** (13,485 down to 354)

| prior tests | real | shuffled | gap |
| ---: | ---: | ---: | ---: |
| 0 | 0.748 | 0.807 | -0.059 |
| 1 | 0.769 | 0.795 | -0.026 |
| 2 | 0.782 | 0.794 | -0.012 |
| 3 | 0.785 | 0.781 | +0.004 |
| 4 | 0.791 | 0.804 | -0.014 |
| 5 | 0.806 | 0.791 | +0.015 |

The real rate rises monotonically across six buckets on both clocks while the
shuffled rate falls, so the gap widens from about -6 points to about +4. 1h
rises over the first five buckets and then runs out of sample; 4h has 858
touches at the first test and 18 at the sixth, and shows nothing either way.

So the paper's central claim does hold here, on a different sample, a
different decade and four clocks it was not measured on - and it agrees with
`bjorgum.md`, which measured a different zone construction on three
instruments and found the same direction far more strongly (a fresh zone at 4h
fails its first test 65.4% of the time against 25.3% for one tested three to
five times).

**Their decay claim cannot be tested with their own detector.** A level is the
extreme of a rolling window, so it cannot outlive that window: with a 60-bar
window every touch is under 60 bars old and the age buckets past that are
empty on all four clocks. Within the window there is no decay either - 5m runs
0.770 at 0 to 20 bars and 0.781 at 21 to 60. The paper's own list of
simplifications includes "levels are assumed not to outlive the window", and
this is what that costs: the decay result needs a detector with memory, which
is a different study.

## Finding 4: the transition-zone freshness effect is 97% re-detection

Measured without merging, origin zones look like the strongest result in the
file and the opposite of Finding 3 - a fresh zone bounces **more**:

| clock | fresh | tested once | real drop | shuffled drop |
| --- | ---: | ---: | ---: | ---: |
| 5m | 0.805 | 0.758 | **-4.7 pp** | +0.6 pp |
| 15m | 0.819 | 0.775 | **-4.4 pp** | +2.6 pp |
| 1h | 0.841 | 0.801 | **-4.0 pp** | +2.6 pp |
| 4h | 0.807 | 0.826 | +1.9 pp | -3.6 pp |

At 5m that is 9,259 fresh touches against 7,470, a drop of about seven
standard errors, with a shuffled market flat at 0.842 to 0.848. It passes the
shuffle, it passes the distance-matched placebo, and it is wrong.

**The detector had no merge rule.** A displacement out of an area the market
has been trading around for a week produces a *new* zone with its visit count
reset to zero, so "fresh" can mean "a re-detection of a thoroughly tested
area". `bjorgum.md` folds overlapping same-side zones together and carries
their visits across precisely for this reason.

Folding overlapping zones the same way, at 5m:

| prior tests | n, no merge | n, merged | merged real | merged shuffled | gap |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 9,259 | **308** | 0.781 | 0.819 | -0.038 |
| 1 | 7,470 | 283 | 0.730 | 0.792 | -0.062 |
| 2 | 6,175 | 274 | 0.768 | 0.811 | -0.043 |
| 6-50 | 17,152 | 7,184 | 0.764 | 0.815 | -0.051 |

**9,259 fresh touches become 308.** Thirty touches in thirty-one were the first
visit to a zone that had been drawn over ground price had already tested. What
is left runs 0.781 against 0.730, which is the same direction and 1.5 standard
errors rather than seven, and the shuffled market drops by the same amount
(0.819 to 0.792), so the gap does not move.

The idea is not refuted - 308 touches cannot refute anything - but the evidence
for it was almost entirely an artefact of how the zone was identified, which is
Finding 2 again on a different detector. A level study is a study of a key.

## Finding 5: none of it is a trade, and the reason is structural

Every touch above was also priced as a fade: entered the bar after the touch,
one-ATR stop, target swept from 0.5 to 2.0 ATR, spread charged.

The fresh merged origin zone at 5m, 308 touches:

| target | breakeven win rate | measured win rate | mean R | t |
| ---: | ---: | ---: | ---: | ---: |
| 0.50 | 0.667 | 0.627 | -0.119 | -2.9 |
| 0.75 | 0.571 | 0.519 | -0.150 | -3.0 |
| 1.00 | 0.500 | 0.464 | -0.131 | -2.3 |
| 1.50 | 0.400 | 0.371 | -0.131 | -1.9 |
| 2.00 | 0.333 | 0.315 | -0.115 | -1.4 |

The unmerged version, on 9,259 touches, is the same shape at four clocks and
five targets: **the measured win rate equals `1 / (1 + target)` to sampling
error in all twenty cells**, and the mean is negative by roughly the spread.
That is `a-fade-win-rate-is-structural` demonstrated as cleanly as it can be -
the reward-to-risk sets the win rate and the level contributes nothing to it.

The same thing happens to Finding 3's real effect. At 5m the bounce rate rises
from 0.763 to 0.804 across the prior-test buckets while the fade's P&L goes the
**other way**, from -0.010 R to -0.089 R, because the rate a 1:2 fade needs
rises with it - 0.353 to 0.366. A well-tested level bounces more often and pays
less when it does, so the two cancel.

This is `the-origin-picks-a-distance-not-a-probability` on a third detector.
A bounce - leaving the zone the way price came, within 48 bars - happens about
78% of the time and says nothing about whether price then travels half an ATR
before it travels one the other way. The two are almost independent, and only
the second is a trade.

## What would change any of this

- **A different exit.** ~~Every arm here is a fixed-geometry bracket.~~
  **Measured, and closed: see [`excursion.md`](excursion.md).** The excursion
  distribution was followed over 48 bars and swept across 42 stop-and-target
  pairs on four clocks and both level sources. The asymmetry is real (+0.131
  ATR of median favourable-minus-adverse at 15m against a placebo's -0.057)
  and no geometry captures it: the surface average matches the shuffled
  market's, the best cell sits somewhere different in all eight blocks (and
  needed t = 2.21 to mean anything, which none reached), and
  every stop under one ATR turned out to be measuring this file's own
  within-bar tie rule. What that work did find is a bound: the same trade taken
  only on the touches that bounced earns +0.12 to +0.28 R at a four-bar hold
  with no stop, so the open question is the classification at the touch and
  never was the exit.
- **Merging for the swing arm.** The pivot-bar key de-duplicates naturally,
  but it does not fold two pivots at the same price into one level the way
  `bjorgum.md` does. Finding 3 would be stronger or weaker under that rule and
  the direction is not predictable from here.
- **Round numbers on a finer grid.** Osler's grid is the 1999 four-decimal
  quote. The modern EURUSD trades five decimals, and whether the clustering
  moved with it is a separate measurement on the same framework - one line.
- **More instruments.** Everything here is EURUSD. `bjorgum.md` ran three.

## Reproducing

    .venv/bin/python research/ideas/levels_papers.py

About twenty-five minutes on four clocks and two catalogues.
