# Mean reversion on EURUSD, 5m to 4h

Measured 2026-12-09. Code: `research/ideas/filters.py` (`across_clocks`).
Data: 600,000 EURUSD 5m bars, 2018-10-23 to 2026-11-12, aggregated to
15m/1h/4h with right-closed bins. Cost: one median round-trip spread per
trade, from the catalogue quotes, charged in R.

The thesis under test was that EURUSD mean-reverts intraday. **It does**, the
effect strengthens monotonically as the clock shortens, and most of what it
first appeared to be worth was a fill convention.

## The rule

A fade of a rolling z-score: `z = (close - SMA(n)) / sd(n)`, enter against the
stretch when `abs(z)` first reaches 2.0, exit at a target, stop if the stretch
doubles against the position (`side * z <= -4`).

**Bollinger bands and a z-score are the same rule here.** The band *is* a
z-threshold on a rolling mean and sd; there is no second idea to test. A
genuinely different normaliser is `zret`, which divides by the dispersion of
one-bar returns scaled to the window rather than by the dispersion of the
level. It has an identical payoff shape and fires 28x less often, so it is
noise at every clock and is not reported below.

## Finding 1: why a 63-68% win rate still loses

| clock | rule | trades | win rate | breakeven | mean win | mean loss | net R/trade |
|---|---|---|---|---|---|---|---|
| 4h | bb10 | 687 | 0.623 | **0.639** | +1.118 | -1.982 | **-0.050** |
| 4h | bb20 | 479 | 0.633 | 0.628 | +1.362 | -2.300 | +0.017 |
| 1h | bb20 | 2,051 | 0.634 | 0.611 | +1.553 | -2.439 | +0.091 |
| 15m | bb20 | 7,807 | 0.667 | 0.647 | +1.529 | -2.801 | +0.087 |
| 5m | bb20 | 22,630 | 0.677 | 0.647 | +1.514 | -2.776 | +0.130 |

The loss averages about **1.8x the win**, so the breakeven win rate
`L / (W + L)` is 0.59 to 0.65 - and the rule wins 0.62 to 0.68. The two sit on
top of each other at every clock.

**A fade's high win rate is structural, not an edge.** Taking profit at fair
value caps the win at roughly the 2 sd that was faded, while the stop allows
twice that. `bb10` at 4h loses for exactly one reason: 0.623 against a
requirement of 0.639, short by 1.6 points. The win rate on its own carries no
information about whether such a rule pays; only its distance from
`L / (W + L)` does.

## Finding 2: the far band is the better target, and the decomposition says why

Holding for the **opposite** band (a ~4 sd traverse) instead of fair value:

| clock | exit at mean | exit at far band |
|---|---|---|
| 5m | +0.130 | **+0.198** |
| 15m | +0.087 | **+0.154** |
| 1h | +0.091 | **+0.136** |
| 4h | +0.017 | +0.017 |

The mean win roughly doubles, +1.51 to +2.85 R, while the win rate falls only
two points, 0.677 to 0.655. **So the breakeven requirement falls** - 0.647 to
0.629 - because the win grew faster than the win rate dropped. That is the
condition under which widening a target helps, and it is checkable in advance
from the decomposition rather than by search.

Holding time rises from 13.7 to 43.5 bars, so this is a different trade with
different overnight and weekend exposure, not a free improvement.

## Finding 3: most of the 5m edge was the fill convention

**A decision taken on bar `i` cannot be filled at bar `i`'s close**, because
that close is an input to the decision. For a rule that fades an extreme
close, being filled *at* that extreme is how a backtest harvests the bar's own
microstructure noise and reports it as reversion. With every fill moved to the
next bar's close - the earliest price a live rule could get:

| cell | fill at deciding close | fill next bar | share lost |
|---|---|---|---|
| 5m bb20 | +0.130 | **+0.042** | 68% |
| 5m bb20far | +0.198 | **+0.078** | 61% |
| 5m bb10far | +0.192 | +0.087 | 55% |
| 15m bb20 | +0.087 | +0.051 | 41% |
| 15m bb20far | +0.154 | **+0.128** | **17%** |
| 1h bb20far | +0.136 | +0.053 | 61% |
| 4h bb20far | +0.017 | +0.071 | - |

**Two thirds of the headline 5m edge was the fill.** What survives is +0.04 to
+0.13 R per trade. At 13,735 trades with a per-trade dispersion near 4 R the
standard error is about 0.034, so `bb20far` at 5m is roughly 2.3 standard
errors from zero and `bb20far` at 15m about 1.9. Positive, consistent in sign
across four clocks, and **marginal** - not the 6-sigma result the first pass
implied.

The 4h rows move the *other* way under the next-bar fill. At 299-479 trades
that is noise, and it is the clearest signal that 4h is not where this is
measurable.

## Finding 4: the gradient is the real result

Gross of cost, with next-bar fills, reversion per trade rises as the clock
shortens at every step. Cost in R rises faster in the other direction: 0.008 R
per trade at 4h against 0.074 R at 5m, a factor of nine, which is
`a-shorter-clock-multiplies-cost-in-r` measured on a reversion rule rather
than a trend one.

So the two forces oppose each other and the net optimum sits in the middle of
the range, around 15m with a far-band target, rather than at the fastest clock
where the raw effect is largest.

## What has not been done, and must be before this is believed

1. **A shuffled control.** Every result here is on the real series only. The
   trend work in [`ema-filters.md`](ema-filters.md) found the shuffled arm
   *beating* the real one on slow clocks, which is exactly the kind of surprise
   that only a control produces. **This is the most important gap.**
2. **Real spread, not a median.** One median round-trip is charged per trade.
   The catalogue carries one synthesised quote per bar, so the spread's
   variation - and its widening precisely at the extremes this rule enters on -
   is not modelled. A fade rule enters when the market is stretched, which is
   when the spread is worst, so this cost model is biased in the rule's favour
   in exactly the wrong place.
3. **Slippage and partial fills** at 22,630 trades. None modelled.
4. **Subperiod stability.** Eight years, one number. The desk's edge-life
   horizons are 7 days, 3 months and a year; a single full-sample mean says
   nothing about whether this was present throughout or came from one regime.
5. **The 2.0 threshold and the spans were not swept**, deliberately - sweeping
   them before a control is in place would only find the best noise.

## Finding 5: the recommended band settings are not distinguishable from their neighbours

A grid of the settings usually recommended for EURUSD, next-bar fills, judged
on the mean with a standard error attached:

| clock | span | sd | target | trades | net R/t | se | t |
|---|---|---|---|---|---|---|---|
| 5m | 10 | 1.5 | mid | 52,690 | -0.012 | 0.009 | -1.2 |
| 5m | 10 | 2.0 | far | 18,532 | +0.087 | 0.035 | **2.5** |
| 5m | 14 | 2.0 | mid | 27,952 | +0.037 | 0.015 | 2.4 |
| 5m | 20 | 2.0 | mid | 22,630 | +0.042 | 0.020 | 2.1 |
| 15m | 20 | 2.0 | far | 4,838 | +0.128 | 0.077 | 1.7 |
| 15m | 20 | 2.2 | far | 3,903 | +0.162 | 0.095 | 1.7 |
| 15m | 20 | 2.5 | far | 2,564 | +0.176 | 0.151 | 1.2 |
| 1h | 20 | 2.5 | far | 781 | +0.182 | 0.191 | 1.0 |
| 4h | 50 | 2.0 | far | 151 | +0.523 | 0.443 | 1.2 |
| 4h | 50 | 2.5 | mid | 128 | -0.217 | 0.361 | -0.6 |

**Widening the band raises R per trade almost automatically and raises
significance not at all.** At 15m the mean climbs +0.128, +0.162, +0.176 as the
threshold goes 2.0, 2.2, 2.5, while the standard error nearly doubles and `t`
*falls* from 1.7 to 1.2. A wider band produces fewer and larger trades, which
moves the mean without adding information. The 4h/50 cell at +0.523 R is this
in its purest form: a headline number on 151 trades with a standard error of
0.443.

Within the recommended 5m range the sign **flips** - span 10 at 1.5 sd into the
mean is -0.012, span 10 at 2.0 sd into the far band is +0.087. The only pattern
that holds across the whole grid is the far target, and the only cells reaching
`abs(t) > 2` are those with the largest trade counts. The settings are not
wrong; they are indistinguishable from their neighbours, which is what a
parameter recommendation on this surface can be.

## Finding 6: Nautilus `Swings` is a trend rule, and both directions lose

Treating `nautilus_trader.indicators.trend.Swings` as a fade: enter on the bar
where `changed` fires, in the new swing's `direction`, exit at the next turn.
The confirmation is late by construction, so the decision bar is the
confirmation bar and never the swing bar.

| clock | period | trades | win rate | meanW | meanL | net R/t | t | bars held |
|---|---|---|---|---|---|---|---|---|
| 15m | 3 | 46,674 | 0.423 | +1.137 | -0.938 | -0.061 | **-8.1** | 4.3 |
| 15m | 5 | 28,820 | 0.396 | +1.567 | -1.153 | -0.076 | -6.1 | 6.9 |
| 15m | 10 | 14,439 | 0.367 | +2.497 | -1.611 | -0.106 | -4.1 | 13.9 |
| 15m | 20 | 7,236 | 0.351 | +3.881 | -2.264 | -0.105 | -2.0 | 27.6 |
| 1h | 20 | 1,812 | 0.369 | +3.511 | -2.045 | +0.006 | 0.1 | 27.5 |
| 4h | 20 | 396 | 0.399 | +3.476 | -2.124 | +0.110 | 0.6 | 32.0 |

**The payoff shape says it is not mean reversion.** A win rate below 0.50 with
the mean win *larger* than the mean loss is the trend-following signature, the
exact mirror of the band rules above. Riding a swing to its next turn is a
trend trade however the entry is described, which is a useful reminder that a
rule's category is set by its exit as much as its entry.

**And the significant negative result is not a free positive one.** Cost is
paid whichever way the position is taken, so inverting it does not flip the
sign:

    gross       = net + cost  = -0.061 + 0.039 = -0.022
    inverse net = -gross - cost = +0.022 - 0.039 = -0.017

At 15m the round-trip spread, 0.039 R, is wider than the gross effect of
0.022 R, so **both directions lose**. About 60% of the headline -0.061 is the
spread rather than the rule. A `t` of -8.1 on net is a `t` near -2.7 on gross,
and an inverted rule would still be negative.

## Finding 7: the ADX regime claim is backwards

The usual caveat says an outer-band touch is a reliable fade below ADX 20, and
that above ADX 25 price walks the band and the fade becomes consecutive losses.
Both halves are predictions about the **same** trades, so only the split
changes and no new rule is needed. `bb20`, next-bar fills:

| clock | regime | trades | win | needs | net R/t | se | t |
|---|---|---|---|---|---|---|---|
| 5m | adx < 20 | 2,760 | 0.642 | 0.640 | +0.011 | 0.061 | 0.2 |
| 5m | 20-25 | 5,425 | 0.634 | 0.626 | +0.032 | 0.041 | 0.8 |
| 5m | adx > 25 | 14,445 | 0.633 | 0.620 | **+0.052** | 0.025 | **2.1** |
| 15m | adx < 20 | 957 | 0.641 | **0.652** | **-0.050** | 0.102 | -0.5 |
| 15m | 20-25 | 1,861 | 0.635 | 0.615 | +0.081 | 0.065 | 1.2 |
| 15m | adx > 25 | 4,989 | 0.629 | 0.615 | +0.059 | 0.042 | 1.4 |
| 1h | adx < 20 | 197 | 0.635 | **0.698** | **-0.281** | 0.214 | -1.3 |
| 1h | adx > 25 | 1,391 | 0.610 | 0.585 | +0.093 | 0.072 | 1.3 |
| 4h | adx < 20 | 54 | 0.685 | 0.660 | +0.103 | 0.351 | 0.3 |
| 4h | adx > 25 | 328 | 0.607 | 0.603 | +0.014 | 0.137 | 0.1 |

**The ranging regime is the worst place to fade a band, not the best.** It is
negative at 15m and 1h, and positive but indistinguishable from zero at 5m. The
trending regime is the only one anywhere in this study reaching `t > 2`. The
direction is the same at 5m, 15m and 1h; the 4h rows reverse it on 54 to 328
trades, which is noise.

**The mechanism is in `needs`, not in the win rate.** Win rates barely move
across regimes - 0.61 to 0.69 everywhere - so the claim's premise that fades
stop working in a trend is not visible in how often they win. What moves is the
breakeven requirement: 0.652 below ADX 20 against 0.615 above ADX 25 at 15m. In
a trending regime the fade's payoff ratio is *better*, because when reversion
does arrive it travels further.

So "walking the band" is a real phenomenon and the stop already prices it. What
the trend adds on top is a larger win on the touches that do revert, and that
is the term the claim omits.

**Read the strength of this carefully.** Only one cell clears `t = 2`. The
evidence here is the consistency of the sign across three clocks and the
monotone `needs` column, not any single number, and the whole table still lacks
the shuffled control named above.

## Finding 8: twelve oscillators, and the only robust effect is the exit

Every Nautilus oscillator exposing a scalar, each **z-scored over its own
trailing 100 bars** and faded at the same `abs(z) >= 2` as the bands, so a
dozen free thresholds are replaced by one and only the signal changes. Code:
`research/ideas/oscillators.py`. EURUSD 15m, next-bar fills, cost in R.

| signal | target | trades | win | needs | net R/t | se | t |
|---|---|---|---|---|---|---|---|
| cci | far | 2,699 | 0.577 | 0.546 | +0.323 | 0.146 | **2.2** |
| rel vol index | far | 2,761 | 0.574 | 0.550 | +0.238 | 0.135 | 1.8 |
| rate of change | far | 2,060 | 0.593 | 0.567 | +0.214 | 0.121 | 1.8 |
| bias | far | 2,489 | 0.568 | 0.543 | +0.169 | 0.092 | 1.8 |
| stochastics | mid | 1,787 | 0.600 | 0.573 | +0.097 | 0.059 | 1.6 |
| chande | far | 2,006 | 0.569 | 0.553 | +0.195 | 0.190 | 1.0 |
| rsi | far | 2,044 | 0.569 | 0.556 | +0.159 | 0.191 | 0.8 |
| keltner pos | far | 2,674 | 0.588 | 0.576 | +0.115 | 0.140 | 0.8 |
| rsi | mid | 3,522 | 0.598 | 0.605 | -0.029 | 0.048 | -0.6 |
| bias | mid | 3,712 | 0.568 | 0.575 | -0.024 | 0.036 | -0.7 |
| linear reg cfo | mid | 5,924 | 0.441 | 0.461 | -0.042 | 0.019 | **-2.3** |

**Two cells reach `abs(t) = 2` out of 24, and chance predicts 1.1.** One of the
two is negative. Nothing here beats the Bollinger baseline on its own terms,
and at 1h the best cell falls to `t = 0.9`.

**The pattern that does hold is the target, not the signal.** Ten of the top
twelve rows are `far` and the bottom of the table is almost entirely `mid`.
Twelve different constructions - momentum, volatility position, deviation from
a regression - all tilt the same way on where to exit.

That is weaker evidence than it looks *and* stronger than the correction
implies, for the same reason: these oscillators are all functions of recent
price and so are heavily correlated. They are not 24 independent tries, so the
Bonferroni threshold is too harsh; equally, twelve agreeing signals are not
twelve pieces of evidence. The defensible statement is that **the far-band exit
is the only part of this family of rules with support across the study**, which
is the same conclusion Finding 2 reached from the payoff decomposition alone.

Volume oscillators (`OnBalanceVolume`, `Pressure`, `KlingerVolumeOscillator`,
VWAP) were **excluded rather than tested**: this feed has no DOM and
`real_volume` is 0, so they would be reading tick arrival counts, not flow.

## Finding 9: the fourteen indicators are about four bets

Ten scalar oscillators, 15m, correlated against each other over 200,000 bars:

| signal | mean abs corr with the other nine | max |
|---|---|---|
| rsi | 0.818 | 0.977 |
| keltner pos | 0.805 | 0.977 |
| chande | 0.779 | 0.940 |
| stochastics | 0.768 | 0.910 |
| cci | 0.745 | 0.893 |
| bias | 0.724 | 0.880 |
| rate of change | 0.690 | 0.880 |
| rel vol index | 0.649 | 0.802 |
| aroon | 0.632 | 0.700 |
| psychological | **0.624** | 0.802 |

The first principal component explains **75.7%** of the variance, and four
components cover 90%. So this is **about four independent bets, not fourteen**:
momentum exhaustion, statistical distance and trend overextension are three
arithmetic routes to one quantity - where price sits against recent price.
`KeltnerChannel` and `KeltnerPosition` returned numbers identical to three
decimals, which is the same point at its limit.

This cuts both ways on correction. A Bonferroni threshold over 24 cells is too
harsh when the cells share 76% of their variance; equally, twelve indicators
agreeing is close to one indicator repeated, so their agreement is not twelve
pieces of evidence. **PSY is the most independent signal of the ten**, because
it is the only one that discards magnitude - and it is also the worst
performer.

## Finding 10: two scale bugs, one of them in the usual description

Measured output ranges on 1h, 20,000 bars, before trusting any threshold:

| signal | min | p50 | max | the usual trigger | correct? |
|---|---|---|---|---|---|
| rsi | 0.043 | 0.498 | 0.959 | 30 / 70 | **no - it is 0-1** |
| keltner pos | -2.604 | -0.006 | +2.430 | < 0 / > 1 | **no - centred on 0** |
| stochastics | 0.000 | 49.871 | 100.000 | 20 / 80 | yes |
| chande | -79.159 | -0.623 | +78.203 | -50 / +50 | yes |
| psychological | 7.143 | 50.000 | 100.000 | 25 / 75 | yes |

Nautilus `RelativeStrengthIndex` returns **0-1**. On a 30/70 trigger "below 30"
is true on every bar and "above 70" on none, so a crossing can never fire -
the rule took **0 trades**, which reads exactly like a null result and is not
one. `KeltnerPosition` is centred on 0 in k-multiples, not the 0.0/0.5/1.0
band scale it is usually described with; "buy below 0, sell above 1" would buy
every bar under the midline while selling only half the upper touches.

**A rule that takes no trades and a rule with no edge look identical in a
results table.** Measure the indicator's range before setting a threshold on
it.

## Finding 11: the native triggers refute the adaptive sweep's best cell

The same twelve signals on their own fixed thresholds (RSI 0.30/0.70,
CCI +/-100, stochastics 20/80, PSY 25/75, Aroon +/-90, percentiles for the
unbounded ones), against the adaptive `abs(z) >= 2` of Finding 8:

| signal | exit | adaptive `t` | native `t` | native net R/t |
|---|---|---|---|---|
| cci | far | **+2.2** | **+0.4** | +0.013 |
| rel vol index | far | +1.8 | +0.2 | +0.018 |
| bias | far | +1.8 | +0.8 | +0.072 |
| rsi | far | +0.8 | +0.1 | +0.011 |
| aroon | far | +1.3 | +1.2 | +0.144 |

**CCI-far was the best cell in the study and does not survive
reparameterisation.** Same indicator, same clock, same bars; the threshold
convention moved it from +0.323 R at `t = 2.2` to +0.013 R at `t = 0.4`.
Nothing at 15m now clears `abs(t) = 2`. The one cell that does - 1h rate of
change to the mean, `t = 2.1` - has the opposite sign at 15m.

Donchian as a false-breakout fade was tested as the one construction here that
is not a restatement of the others: +0.015 R at `t = 0.5` into the mid, and
+0.496 R at `t = 0.7` on 641 far-target trades. No support either way.

## Finding 12: PSY's magnitude blindness is real and is not what limits it

PSY counts up-bars and ignores their size, so twelve two-pip bars and twelve
fifty-pip bars read identically. Attacked two ways. EURUSD, next-bar fills,
with a matched coin at the same keep rate over eight seeds.

**As filters on PSY's own trades** (15m base: 5,012 trades, +0.003 R):

| filter | kept | keepW | keepL | lift | net R/t | coin R/t |
|---|---|---|---|---|---|---|
| atr expanding | 0.48 | 0.473 | 0.496 | **-0.023** | +0.014 | +0.003 sd 0.054 |
| band pierce | 0.22 | 0.215 | 0.235 | -0.019 | -0.083 | -0.014 sd 0.122 |
| climax range 1.8x | 0.06 | 0.055 | 0.060 | -0.005 | -0.151 | -0.061 sd 0.199 |
| climax + wick reject | 0.01 | 0.016 | 0.013 | +0.003 | **+0.573** | +0.016 sd **0.408** |
| impulse body 1.2x | 0.06 | 0.062 | 0.067 | -0.005 | -0.068 | -0.044 sd 0.164 |
| weighted psy agrees | 0.78 | 0.770 | 0.787 | -0.017 | -0.030 | -0.003 sd 0.026 |

**Every lift at 15m is zero or negative.** Not one of these filters separates
winners from losers. The `+0.573` cell is what the 70%-of-winners criterion
exists to catch: it keeps 1% of trades, its lift is +0.003 - it kept winners
and losers at the same rate - and it sits 1.4 standard deviations above a coin
whose own spread is 0.408. It selected *larger* trades, not better ones. Its
wick-rejection condition is also partly definitional, since a wide bar closing
off its extreme is one that has already reverted.

At 1h the best is `atr expanding` at lift +0.035 and +0.137 R against a coin of
+0.083 sd 0.099 - half a standard deviation - and it keeps 45% of winners,
failing the 70% bar outright.

**And the repair at source does nothing:**

| signal | trades | net R/t 15m | net R/t 1h |
|---|---|---|---|
| psy (count of up-bars) | 5,012 | +0.003 | +0.092 |
| psy (share of range from up-bars) | 4,527 | -0.004 | +0.097 |

Replacing the count with a range-weighted share - fixing the blindness exactly
where it lives, with no trades discarded - returns the same answer on both
clocks. **The diagnosis is a correct description of the statistic and is not
the binding constraint.** That distinction is worth keeping: a flaw being real
does not make it the reason a rule fails, and only the repair tells you which.

## Finding 13: the pullback conjunction is self-defeating

PSY exhaustion inside a macro trend, entered on an impulse candle, stop 1 ATR
and target 2 ATR, with the macro filter flipped as the control. EURUSD 15m:

| arm | trades | win | meanW | meanL | R:R | needs | net R/t | t |
|---|---|---|---|---|---|---|---|---|
| with trend | **48** | 0.312 | +1.955 | -1.042 | 1.88 | 0.348 | -0.105 | -0.5 |
| against trend | 155 | 0.419 | +1.941 | -1.035 | 1.88 | 0.348 | +0.213 | 1.8 |
| no filter | 226 | 0.394 | +1.945 | -1.037 | 1.88 | 0.348 | +0.138 | 1.4 |
| coin, matched rate | - | - | - | - | - | - | -0.073 sd 0.083 | |

**Reward-to-risk is a parameter, not a result.** Every arm reads 1.88 because
the stop is 1 ATR and the target 2. A pullback engine is often recommended for
its larger R:R, but R:R is set by typing it; all a rule can earn is a hit rate
above the breakeven that choice implies, here 0.348. Counter-trend clears it
at 0.419, with-trend does not at 0.312.

**And the conditions fight each other.** Marginal rates against the
conjunction, 15m:

| condition | rate |
|---|---|
| uptrend (close > 200 EMA, 50 > 200) | 0.4224 |
| PSY(12) <= 25 | 0.0652 |
| at or below the 50 EMA | 0.6435 |
| bullish impulse, body > 1.2 ATR | 0.0292 |
| **all four** | **0.000130** against 0.000518 if independent |

The four-way conjunction is **4x rarer than independence predicts at 15m and
7x rarer at 1h** (0.000080 against 0.000560). Nine red bars in twelve usually
*takes* price below the 50 EMA, so "deep pullback" and "still in an uptrend"
are negatively dependent by construction. That is why 48 trades at 15m, 7 at
1h and 3 at 4h: the rule is not selective, it is structurally rare, and at the
slower clocks it is untestable and untradeable alike.

## Finding 14: return-path character, the one place PSY separated - and it reverses

Already settled and not re-tested: price returns to a displacement origin
about 82% of the time, a distance-matched placebo reproduces that rate, and
entering there lost on the entry rather than the target. The new question is
whether *how* price came back separates a bounce from a break.

1,067 retests at 15m, base -0.024 R. `R@imp` prices the outcome in ATR at the
impulse instead of at entry, so ATR decay cannot shrink the denominator:

| filter | kept | keepW | keepL | lift | R/t | t | R@imp | pips/t |
|---|---|---|---|---|---|---|---|---|
| psy not extreme | 0.68 | **0.762** | **0.610** | **+0.152** | +0.096 | 1.8 | +0.061 | +0.60 |
| psy choppy 40-60 | 0.32 | 0.364 | 0.287 | +0.077 | +0.172 | 1.9 | +0.116 | +0.66 |
| atr decayed <1.0 | 0.49 | 0.524 | 0.468 | +0.056 | +0.099 | 1.4 | +0.045 | +0.69 |
| atr expanded >1.2 | 0.16 | 0.171 | 0.155 | +0.015 | -0.052 | -0.5 | -0.084 | -0.50 |
| v-shape <=1x | 0.56 | 0.535 | 0.578 | -0.043 | **-0.135** | **-3.6** | -0.142 | -0.83 |

`psy not extreme` keeps 76% of winners while cutting 39% of losers - the only
filter in this study to clear the 70%-of-winners and 30-50%-of-losers bar - and
it stays positive in `R@imp` and in raw pips, so it is not the ATR denominator.

**Then every one of those lifts changes sign at 1h.** `psy choppy` +0.077 goes
to -0.108, `slow return >4x` -0.005 to -0.168, `v-shape` -0.043 to +0.126.
This one is a genuine contradiction rather than imprecision: the two lift
estimates for `psy not extreme` differ by 0.26 against a combined standard
error of 0.066, which is **3.9 standard errors apart**. A property of return
paths should not invert between 15m and 1h bars drawn from the same prices.
Until a third clock and a shuffled control are run, the 15m result stands as
unexplained rather than as an edge.

## Finding 15: PSY's value is as a state, and its two blind spots are both empty

Five dynamic forms, each faded on its own trailing 10th/90th percentile so no
form gets a threshold advantage. EURUSD 15m:

| form | trades | net R/t | t |
|---|---|---|---|
| psy(10) plain | 11,156 | +0.006 | 0.2 |
| psy z (binomial null) | 11,156 | +0.006 | 0.2 |
| fast - slow, PSY(10) - PSY(100) | 8,012 | +0.035 | 1.1 |
| psy velocity | 19,346 | -0.020 | -1.5 |
| longest run excess vs a coin | 3,626 | -0.063 | -0.8 |
| signed current run | 27,115 | -0.015 | **-2.3** |

**The binomial z returned numbers identical to plain PSY, which is a proof
rather than a coincidence.** `z = (PSY/100 - 1/2) / sqrt(1/(4n))` is monotone
in PSY and the trigger is a trailing percentile, so the two are the same rule
on the same bars; the identical 11,156 trades confirm the harness. The z is
worth having only against a **fixed** threshold, where it is the principled
repair for the 25/75 collapse above period 30. Under a rank-based trigger it
cannot differ - the same reason scale and offset are rank identities.

**Both of PSY's blind spots are empty.** Repairing magnitude did nothing
(Finding 12); repairing order is worse than nothing, with `signed current run`
at -0.015 R and `t = -2.3` over 27,115 trades. What PSY discards was not
hiding an edge.

Finally, the use the evidence does point at. PSY is the most independent
signal of the fourteen, so it is the natural *conditioner* rather than
trigger. Band fade base at 15m: 7,767 trades, +0.053 R, `t = 1.6`.

| conditioned on | kept | keepW | keepL | lift | net R/t | t | coin R/t |
|---|---|---|---|---|---|---|---|
| divergence agrees | 0.49 | 0.497 | 0.475 | +0.022 | **+0.123** | 2.5 | +0.056 sd 0.04 |
| psy agrees with the fade | 0.71 | 0.719 | 0.695 | +0.024 | +0.087 | 2.1 | +0.050 sd 0.02 |
| psy against the fade | 0.08 | 0.079 | 0.088 | -0.009 | **-0.199** | -1.7 | +0.077 sd 0.16 |

The direction is coherent - agreement helps, disagreement hurts - and the best
cell is **1.7 coin standard deviations**, which is not enough. The 1h figures
invert, but unlike Finding 14 that inversion is **not** a contradiction:
+0.024 +/- 0.011 against -0.006 +/- 0.023 differ by 1.2 standard errors, which
is 1h having a quarter of the data, not the clocks disagreeing.

## Finding 16: the return-path lift is mechanical - a shuffled series reproduces it

Finding 14 left one filter standing: `psy not extreme` kept 76% of winners
while cutting 39% of losers at 15m, the only cell in this study to clear the
70%-of-winners bar, and it reversed at 1h by 3.9 standard errors. Resolved by
running four clocks against two controls.

The shuffled catalogue is a valid control here, which had to be checked rather
than assumed. **PSY counts bars closing above the previous bar**, confirmed
from the docstring and from a constructed series of all-green bars with
falling closes reading PSY 0.0 - so it reads the close sequence, which the
shuffle fully randomises: shuffled PSY correlates **0.004** with real PSY while
holding the same marginal rate. Bar colour measured as `close > open` *is*
preserved at 5m (0.998), but no part of this rule reads it.

| clock | arm | n | base R/t | base t | `psy not extreme` lift | nullSD | p |
|---|---|---|---|---|---|---|---|
| 5m | real | 3,363 | **-0.131** | **-5.5** | +0.111 | 0.016 | 0.000 |
| 5m | **shuffled** | 1,661 | -0.042 | -2.0 | **+0.143** | 0.025 | 0.000 |
| 15m | real | 1,067 | -0.024 | -0.6 | +0.152 | 0.029 | 0.000 |
| 15m | **shuffled** | 914 | -0.085 | -2.3 | **+0.108** | 0.032 | 0.000 |
| 1h | real | 298 | -0.110 | -1.4 | -0.002 | 0.055 | 1.000 |
| 1h | shuffled | 201 | +0.015 | 0.2 | +0.117 | 0.065 | 0.100 |
| 4h | real | 94 | **-0.218** | **-2.0** | -0.038 | 0.095 | 0.850 |

**The shuffled arm reproduces the lift, and at 5m exceeds the real one.** A
one-sided approach into a zone means price is travelling hard into it, and
hard-travelling price breaches levels - true of any series containing runs,
including a walk with its return order destroyed. The filter measures approach
speed, which is geometry, not information. Every other filter was already
null: `atr decayed` p = 0.568 and 0.080, `slow return` p = 0.514 and 0.522,
`v-shape` lift p = 0.718 and 0.214.

**The two controls disagree, and that is the lesson.** The circular-shift null
returns p = 0.000 on real data and is not wrong; it asks whether the
label-to-outcome alignment is special, and it is, mechanically. The shuffled
catalogue asks whether the effect needs a real market, and it does not. A
permutation null answers the narrower question, so **permutation significance
without a structural control is how a geometric identity becomes a reported
edge.** Where the two disagree the structural control decides.

One caveat kept on the record: the shuffle leaves a median gap of 0.71
bar-ranges at each 5m bar boundary, so a stop-based rule meets discontinuities
the real series never has. That makes the shuffled *base* figures unreliable -
which is why the comparison above rests on lift, a within-arm quantity, rather
than on the two arms' R per trade.

**And the base case is now settled on four clocks.** Entering at a
displacement origin loses at every one: -0.131 R at `t = -5.5` on 3,363 5m
retests, -0.024 at 15m, -0.110 at 1h, -0.218 at `t = -2.0` at 4h, with the 5m
`v-shape` cell at -0.210 and `t = -9.3`. That reproduces the earlier
fade-to-value result on 4,800 retests across four clocks: the origin is a
target, not an entry, and no measured property of the return path changes it.
