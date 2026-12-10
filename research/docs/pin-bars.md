# The pin bar, pre-registered and rejected twice

Run 2026-12-10. Code: `research/ideas/pin_bars.py`, **committed at `89cf44ef`
before it was run**. Data: GBPUSD, USDJPY and XAUUSD 15m, 100,000 bars each
from `.secrets/broker-fine/`, 2022-09 to 2026-09 - three instruments the
discovery never looked at - with EURUSD 15m carried as a reference arm and
marked as not evidence.

Nothing here is in production.

## What was being tested

[`fuzzy-candles.md`](fuzzy-candles.md) ended on one candidate. Searching 71
composite `FuzzyCandlesticks` labels on EURUSD 15m surfaced a symmetric pair:
a small body with a large lower wick and none above, followed by **+0.359 ATR
up** over four bars and strengthening out of sample to **+0.538 at t 3.3**;
and its mirror, a small body with a large upper wick, followed by **-0.179 at
t -3.0**. Both cleared the 0.036 ATR round trip several times over, and the
symmetry - two halves of one mechanism in opposite directions - was what made
it worth a narrow test rather than filing.

It was a top-8-by-|t| selection from 71 buckets, which is exactly the
multiplicity the search was built to control.

## The primary test, and why it is harder than the discovery

The hypothesis as the literature states it: a bar with a small body and one
large wick, and no significant wick on the other side, is followed by a move
**away from the long wick**. Long lower wick trades long, long upper wick
trades short.

**Direction was deliberately not conditioned on.** The two shapes found had
*opposite* body colours - `dir-1` for the hammer, `dir1` for the star - so
conditioning on direction would have been fitting the discovery twice, and a
pin bar is named for its tail rather than its colour. Two variants only,
`strict` and `loose`, fixed in the committed file. Cost per instrument, read
live off each symbol's own point size and quoted spread, with every arm also
run at twice that. Control: a block-1 twin, whole bars shuffled singly, so a
pin bar in the twin is as real a pin bar as in the market while no adjacent
pair survives.

The rule, fixed before the run: pooled over the three held-out instruments at
15m, h=4, `strict` - positive net R, t at least 2, at least 100 trades, holds
at 2x spread, twin not positive.

## Result: rejected, on 25,328 held-out trades

| pooled arm | trades | win | net R | t | at 2x | t |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| **strict h=4 real** | **25,328** | **0.484** | **-0.0523** | **-5.5** | -0.0875 | -9.2 |
| strict h=4 twin | 25,616 | 0.488 | -0.0297 | -2.8 | -0.0590 | -5.6 |
| strict h=1 real | 34,112 | 0.460 | -0.0477 | -11.8 | -0.0829 | -20.5 |
| strict h=12 real | 15,202 | 0.490 | -0.0366 | -1.6 | -0.0718 | -3.1 |
| loose h=4 real | 47,888 | 0.484 | -0.0391 | -5.5 | -0.0743 | -10.5 |
| loose h=1 real | 91,183 | 0.464 | -0.0486 | -19.2 | -0.0839 | -33.1 |

**All twelve pooled cells are negative, and so is every cell on every
individual instrument.** Two details matter more than the sign:

* **The win rate is below 0.50 everywhere**, 0.458 to 0.498, *before* cost.
  So this is not a real effect eaten by the spread - the directional
  prediction is itself slightly wrong-signed on held-out data.
* **The real market is worse than its own twin** on the primary cell, -0.0523
  against -0.0297. Pin bars in a market with no cross-bar order do better than
  pin bars in the real one.

One consistent asymmetry, worth recording even though both halves lose: the
**short** side is the worse half on all four instruments. `stars only` against
`hammers only` reads -0.0635 / -0.0517 on GBPUSD, -0.0736 / -0.0241 on USDJPY,
-0.0840 / -0.0210 on XAUUSD and -0.0680 / -0.0337 on EURUSD.

**The reference arm fails too.** EURUSD, the discovery's own instrument and
clock, reads -0.0506 at t -3.1. So broadening the label away from the two
exact shapes destroys it even where it was found, which is the first sign that
what was found was the label and not a mechanism.

## The secondary test: the two exact labels, on untouched instruments

Because the primary dropped the direction condition on purpose, a reader is
owed the narrower question as well - not "do pin bars reverse" but "do *these
two shapes* reverse where the search never looked". Added **after** the
primary, so its pre-registration standing is weaker, and reported as the
secondary it is.

| pooled over the three held-out | trades | win | net R | t | twin net R |
| --- | ---: | ---: | ---: | ---: | ---: |
| `hammer dir-1 b1 u0 l3` | 1,185 | 0.498 | **-0.0246** | **-0.5** | -0.0965 |
| `star dir+1 b1 u3 l1` | 7,023 | 0.474 | -0.0609 | -3.3 | -0.0660 |
| both labels | 8,208 | 0.477 | -0.0556 | -3.2 | -0.0704 |

The discovery read **+0.359 R at t 3.5**. The same label on instruments it was
not found on reads **-0.0246 at t -0.5** - fifteen times smaller and the wrong
sign. A coin, at a win rate of 0.498 on 1,185 trades. The star half is
significantly negative and matches its twin to within 0.005 R.

And on EURUSD itself, sampled densely rather than every fourth bar, the hammer
reads **+0.0488 at t 0.7 on 528 trades** against the discovery's +0.359 at
t 3.5 on 239. The effect does not survive a change of sampling on its own
instrument.

## The path, which closes it more cleanly than the point return did

`research/ideas/pin_paths.py`. Every arm above measured one number, the
open-to-open move over `h` bars, and
[`excursion.md`](excursion.md) is the file that argued why that is not enough:
a point return collapses the forward path to a single bit, and a market that
drifts half an ATR and stalls scores the same as one that runs two ATR and
hands it back. If the move happened and was given away, the problem would be
the exit rather than the hypothesis.

It was not. Pooled over the three held-out instruments, 5,379 strict pin bars,
excursions measured in the signal's own direction:

| bars held | fav p50 | adv p50 | fav-adv | twin fav-adv | close R | t |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 0.363 | 0.364 | -0.001 | -0.001 | -0.0388 | -4.0 |
| 2 | 0.532 | 0.523 | +0.009 | -0.012 | -0.0333 | -2.3 |
| 4 | 0.772 | 0.753 | +0.019 | -0.022 | -0.0187 | -0.9 |
| 8 | 1.119 | 1.111 | +0.008 | -0.030 | -0.0401 | -1.4 |
| 16 | 1.633 | 1.663 | **-0.030** | -0.024 | -0.0654 | -1.5 |
| 48 | 3.127 | 3.052 | +0.075 | -0.031 | +0.0095 | 0.1 |

The favourable and adverse excursions are the same size at every mark. The
differences are two hundredths of an ATR against excursions of one to three
ATR, and the sign flips - at sixteen bars the real market is **below** its own
twin. There is no asymmetry for an exit to harvest.

**And the first-passage surface settles it outright.** For a driftless walk,
P(target first, given one of the two is reached) is exactly
`stop / (stop + target)`. The real market's deviation from that benchmark, at
every barrier pair of one ATR and wider:

| stop | target 1.00 | 1.50 | 2.00 | 3.00 |
| ---: | ---: | ---: | ---: | ---: |
| 1.00 | +0.000 | -0.001 | -0.007 | -0.008 |
| 1.50 | -0.005 | -0.005 | -0.010 | -0.011 |
| 2.00 | -0.006 | -0.002 | -0.011 | -0.012 |

**Every cell is within 0.012 of the no-drift value.** Twelve barrier pairs,
5,379 events, and the largest departure is a bit over one percentage point.
After a pin bar, price follows a driftless walk - not a small edge eaten by the
spread, but the absence of drift measured directly, at a precision the point
return could never have given.

Nothing tighter than one ATR is shown, because
`a-sub-atr-barrier-measures-the-tie-rule` records a symmetric quarter-ATR
bracket reading 0.188 below its benchmark **in a shuffled market too**, flat
across every entry delay: at that distance one bar's range spans both barriers
and the tie rule supplies the whole result. Those cells are not measurements.

This also answers a question `excursion.md` left open about level touches,
where 42 stop-and-target pairs produced a surface indistinguishable from a
shuffled market's but the arithmetic benchmark was never printed. Here it is,
and the market sits on it.

## What this closes

The pin bar is closed: the mechanism as stated at t -5.5 on 25,328 trades, and
the two exact labels at t -0.5 and t -3.3 on 8,208. Both with a twin that
matches or beats the real market.

With it the whole `FuzzyCandlesticks` line is closed. Parameters do not matter
(fifteen cells within 0.006 AUC), multi-period stacking hurts, composition
with the five indicators is redundant, 4h is null on every arm, the coarse
label grain carries real information that is smaller than the spread, the fine
grain is mostly multiplicity, and the one candidate the search produced does
not reproduce.

**The thing worth keeping is the method.** A 1,680-label search with `n >= 30`
and `|t| > 2` printed eight convincing shapes with carry rates above 0.5 and
out-of-sample t values above 3. One narrow pre-registered test on three
untouched instruments took the best of them from +0.359 to -0.0246. The twin
and the carry statistic were not enough; **a different instrument was.** That
is the control to reach for first next time.

## Reproducing

    .venv/bin/python -u research/ideas/pin_bars.py
    .venv/bin/python -u research/ideas/pin_bars.py narrow
