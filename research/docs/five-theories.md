# Five pre-registered theories on 28 years of EURUSD 4h: none survive

Run 2026-12-10. Code: `research/ideas/five_theories.py`, **committed at
`8c7d0aaf` before it was run**, so the locked grids and the survival criteria
are in git history ahead of every number below. Data:
`.secrets/broker/eurusd_4h_broker.csv.gz`, the desk's own broker, 44,577 4h
bars, 1999-01-04 to 2026-09-18.

Nothing here is in production.

## The design, and the trap in the data

The design is a human's, pasted on 2026-12-10: build and tune on one
chronological block, then treat the next as untouched evidence. Five theories,
parameter grids fixed in advance, 1 pip round-trip cost with a 2-pip stress,
signals off completed bars and fills at the next bar's open.

**The depth is not what the file looks like.** The broker's 4h series reaches
1977, which is 49 years - but 1977-1998 carries about **258 bars a year**,
which is a *daily* series sitting in the 4h slot, against a consistent 1,600
plus or minus 15 from 1999 onward. EURUSD also did not exist before
1999-01-01. So the apparent 49 years of 4h is 28 years of 4h with a daily
series glued in front of it, and a study that took the file at face value
would have measured the join. Cut at 1999.

| block | span | bars | role |
| --- | --- | ---: | --- |
| IS | 1999-01-01 to 2004-12-31 | 9,648 | choose one cell per theory |
| OOS1 | 2005-01-01 to 2010-12-31 | 9,597 | the design's own test |
| OOS2 | 2011-01-01 to 2026-09-20 | 25,212 | 15.7 years, never inspected |

OOS2 exists only because the pull went further than the design knew. It is
2.6 times OOS1 and it is the stronger evidence of the two.

## The verdict

| theory | locked cell | OOS1 | OOS2 | killed by |
| --- | --- | ---: | ---: | --- |
| T1 breakout | Donchian 100, ADX>20 | +6.0 pips, t 0.3 | **-16.2, t -2.6** | the twin, then OOS2 |
| T2 reversion | z 1.5, no ADX | -4.7, t -0.8 | +0.5 at 1 pip, **-0.5 at 2** | losing in-sample; the cost stress |
| T3 compression | ATR pct<30 of 100 | **+10.3, Sharpe +1.20** | **-6.3, t -2.1** | **the random-entry placebo** |
| T4 exhaustion | 3 bars, RSI 25/75 | **-14.8, Sharpe -2.40** | +0.4 at 1 pip, -0.6 at 2 | its own placebo beat it |
| T5 regime filter | ADX 25 / 20 | worse than random | worse than random | the duty-cycle control |

**Nought of five.** More useful than the verdict is which control did the
killing, because three different ones were decisive and two of them are not in
the design as written.

## The in-sample stage found nothing, and that is the first finding

Across all 23 grid cells, **not one reached t = 2 in a positive direction
in-sample.** The best cells were:

- T1: Donchian 100 with ADX>20, +14.62 pips at **t 0.8, p 0.210**, 91 trades
- T4: 3 bars with RSI 25/75, +5.49 pips at **t 0.9, p 0.181**, 86 trades
- T2: **every cell lost money**, best -4.01 pips at Sharpe -0.53
- T3: **every cell lost money**, best -3.78 pips at Sharpe -0.61

This exposes a real gap in my own pre-registration. It said "select the
highest net Sharpe with at least 60 trades" and did not say "only if it is
positive", so the code dutifully locked a **negative-Sharpe** cell for T2 and
for T3. The honest rule is that when no in-sample cell is positive there is no
theory to lock, and the out-of-sample numbers are reported for completeness
rather than as a test of anything. The rejections stand either way - T2 and T3
also fail out of sample - but the criterion was wrong and running it is how
that surfaced.

## T1: the twin beat it, then the second holdout buried it

| arm | trades | win | breakeven | pips | t | Sharpe | PF | p |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| OOS1 real, 1 pip | 107 | 0.327 | 0.306 | +6.02 | 0.3 | +0.20 | 1.10 | 0.389 |
| OOS1 block-shuffled twin | 100 | 0.360 | 0.323 | **+6.89** | 0.6 | **+0.34** | 1.18 | 0.282 |
| OOS1 random-entry placebo | 187 | 0.257 | 0.266 | -2.90 | -0.2 | -0.12 | 0.95 | 0.603 |
| OOS2 real, 1 pip | 290 | 0.255 | 0.346 | **-16.16** | **-2.6** | -0.91 | 0.65 | 0.992 |
| OOS2 real, 2 pip | 290 | 0.255 | 0.352 | -17.16 | -2.7 | -0.96 | 0.63 | 0.995 |
| OOS2 block-shuffled twin | 277 | 0.296 | 0.314 | -4.16 | -0.4 | -0.18 | 0.92 | 0.672 |

On the design's own block T1 reads as a weak positive at p 0.389, and **a
market with no order in it did better** - the twin's +6.89 against the real
+6.02. On the untouched block it loses 16 pips a trade at t -2.6 while the
twin loses only 4, so the real series is *worse* than its own shuffle. A
Donchian break on EURUSD 4h is not a neutral bet that costs the spread; it is
a bet against something.

## T3: the one that would have been reported as a survivor

| arm | trades | win | breakeven | pips | t | Sharpe | PF | p |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| OOS1 real, 1 pip | 128 | 0.383 | 0.320 | +10.25 | 0.8 | **+1.20** | 1.32 | 0.220 |
| OOS1 real, 2 pip | 128 | 0.383 | 0.326 | +9.25 | 0.7 | +1.08 | 1.28 | 0.249 |
| OOS1 block-shuffled twin | 139 | 0.331 | 0.367 | -2.38 | -0.7 | -0.65 | 0.85 | 0.757 |
| **OOS1 random-entry placebo** | 206 | 0.383 | 0.321 | **+10.63** | **1.1** | **+1.13** | **1.32** | **0.141** |
| OOS2 real, 1 pip | 368 | 0.345 | 0.414 | -6.26 | **-2.1** | -1.36 | 0.75 | 0.981 |
| OOS2 real, 2 pip | 368 | 0.342 | 0.422 | -7.26 | -2.4 | -1.58 | 0.71 | 0.992 |

A Sharpe of +1.20, a profit factor of 1.32, surviving the cost stress, and it
**beat the shuffled twin** - which is three of the five criteria. The theory
is that low ATR predicts a directional breakout. The placebo says otherwise:
with the ATR-percentile condition thrown away and the entries scattered at
random, the same 20-bar breakout with the same 2-ATR trail earned **+10.63
pips at a profit factor of 1.32 and a lower p than the real rule**. The
compression filter contributed nothing. The breakout entry and the trailing
exit did all of it, and whatever they did, OOS2 then reversed at t -2.1.

**This is the case for keeping the random-entry arm.** The shuffled twin asks
"is the cross-bar order real" and answered yes here. Only the placebo asks "is
this particular condition doing anything", and the answer was no.

## T4: it lost where its own placebo won significantly

| arm | trades | win | breakeven | pips | t | Sharpe | PF | p |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| OOS1 real, 1 pip | 106 | 0.528 | **0.634** | -14.80 | -1.5 | **-2.40** | 0.65 | 0.937 |
| OOS1 block-shuffled twin | 98 | 0.500 | 0.520 | -1.84 | -0.3 | -0.47 | 0.92 | 0.627 |
| **OOS1 random-entry placebo** | 206 | 0.602 | 0.513 | **+7.79** | **1.8** | **+2.42** | 1.44 | **0.037** |
| OOS2 real, 1 pip | 242 | 0.529 | 0.524 | +0.38 | 0.1 | +0.10 | 1.02 | 0.461 |
| OOS2 block-shuffled twin | 254 | 0.579 | 0.526 | +5.56 | 1.2 | +1.09 | 1.24 | 0.121 |

**The only bootstrap p under 0.05 in the entire run belongs to a placebo.**
The real rule lost 14.8 pips a trade on the same block. Note also the
breakeven column: a 52.8% win rate looks like a working reversal rule until
the geometry beside it asks for 63.4% - `a-fade-win-rate-is-structural`
earning its keep, and the reason that column is printed at all.

**One honest limitation in the placebo.** `relocate` preserves the number of
*signals*, not the number of *trades*, and a real signal that fires while a
position is already open is skipped whereas a randomly placed one usually is
not - so the placebo takes roughly twice the trades (206 against 106). That
mismatch flatters the placebo's t through sample size, though not its per-trade
expectancy, which is the number compared above. A count-matched placebo is the
fix and it would not rescue T4, which lost at Sharpe -2.40 on its own.

## T5: the ADX filter was worse than switching off at random

Matched on duty cycle - the same fraction of bars allowed through, placed at
random.

| arm | trades | pips | t | Sharpe |
| --- | ---: | ---: | ---: | ---: |
| T1 OOS1 unfiltered | 115 | +8.02 | 0.4 | +0.27 |
| T1 OOS1 ADX > 25 | 93 | +0.62 | 0.0 | +0.02 |
| **T1 OOS1 random, duty 0.50** | 87 | **+18.74** | 0.9 | **+0.56** |
| T1 OOS2 unfiltered | 331 | -16.95 | -2.9 | -0.96 |
| T1 OOS2 ADX > 25 | 254 | **-17.99** | -2.7 | -1.02 |
| T1 OOS2 random, duty 0.48 | 247 | -13.32 | -1.9 | -0.71 |
| T2 OOS1 unfiltered | 455 | -4.70 | -0.8 | -0.47 |
| T2 OOS1 ADX < 20 | 148 | **-11.12** | -1.2 | -1.18 |
| T2 OOS1 random, duty 0.29 | 343 | -3.09 | -0.5 | -0.30 |
| T2 OOS2 unfiltered | 1183 | +0.47 | 0.2 | +0.07 |
| T2 OOS2 ADX < 20 | 428 | +0.81 | 0.2 | +0.12 |
| T2 OOS2 random, duty 0.30 | 878 | +0.03 | 0.0 | +0.00 |

**In three of the four cells the ADX filter is worse than a random filter of
the same duty cycle**, and in the fourth it is +0.81 against +0.03 at t 0.2,
which is nothing. The theory that "trend rules work when ADX > 25 and
mean-reversion rules work when ADX < 20" does not hold on this sample in
either direction. `strategy-rotation-is-not-timeable` recorded every pause
rule tried on this desk matching random pausing; an ADX regime gate is now one
more, and it is the first that measured *worse* than random.

## What this run is worth

Five theories is five rejections, which is the common case and not the point.
The point is the ranking of the controls:

1. **The random-entry placebo was the most valuable control**, and the design
   treated it as secondary. It alone killed T3, which cleared every other
   criterion on the design's own block, and it alone showed T4's edge sitting
   in the placebo rather than the rule.
2. **The second holdout was the second most valuable**, and it existed by
   accident. T1 and T3 both read positive on 2005-2010 and both turn
   significantly negative on 2011-2026, at t -2.6 and -2.1. A design that
   stopped at 2010 would have carried two live hypotheses forward.
3. **The block-shuffled twin mattered least here**, because it mostly agreed
   with the real series - but it was decisive twice, beating the real rule on
   T1/OOS1 and T4/OOS2, and it is the only arm that could have caught a
   finding that was pure bar geometry.
4. **The breakeven column did real work.** T2's 42.9% win rate against a
   55.6% requirement and T4's 52.8% against 63.4% are both rules that read as
   "roughly a coin" and are nothing of the kind.

**And the in-sample stage should have stopped the run.** No cell was
significant in-sample, two theories had no positive cell at all, and the
pre-registration had no rule for that case. That is the thing to fix before
the next pre-registered run, not a parameter.

## Reproducing

    .venv/bin/python -u research/ideas/five_theories.py

About five minutes.
