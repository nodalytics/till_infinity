# The shape of the move after a level touch, and why no exit captures it

Built 2026-12-10. Code: `research/ideas/excursion.py`. Data: EURUSD 5m, 15m,
1h and 4h, 2018-10-23 to 2026-11-12, with the shuffled-return twin beside it.
Spread charged at the measured median relative spread, 1.756e-05.

Nothing here is in production.

## Why it was built

[`levels-papers.md`](levels-papers.md) closed on a negative with a hole in it.
Across four clocks and five targets the fade's win rate came out equal to
`1 / (1 + target)` to sampling error in all twenty cells, and the conclusion
drawn was that the level contributes nothing. That is one step too strong. A
bracket reports a single bit - which barrier was touched first - and discards
the path. Two different markets give the same bit: one where price drifts half
an ATR the right way and stalls, one where it runs two ATR and gives it back.
The first is tradable with a near exit, the second is not tradable at all, and
a 1:2 bracket calls both a loss.

So the path was measured instead of a verdict on it: maximum favourable and
maximum adverse excursion at 1, 2, 4, 8, 16 and 48 bars; the return from
holding k bars with no stop; and a 42-cell first-passage surface over stops of
0.25 to 2.0 ATR and targets of 0.25 to 3.0.

## Three things that would have made it a lie

**Conditioning on the bounce is look-ahead**, so the tradable population is
every resolved touch, faded. The bounce-only arm is reported beside it as
`oracle` and is useful only as a ceiling.

**Overlapping forward windows inflate every t** - at 48 bars of patience, two
touches eleven bars apart share 37 bars of outcome. Every P&L arm here accepts
a touch only when it starts at least 48 bars after the last accepted one. The
quantile arms, where overlap costs nothing but an honest `n`, use all of them
and say which they are.

**A 42-cell grid contains a winner by construction**, so the shuffled market's
own best cell and the average over the whole surface are printed beside the
real ones.

**Added 2026-12-11: the bar a best-of-42 cell has to clear is t = 2.21**, from
`expected_max(42)` in `research/harness/lopezdeprado.py` (the False Strategy
Theorem). Every raw t printed below is a selected maximum and should be read
against 2.21, not against 2.0, and the best-cell columns should be compared
real-against-twin rather than against any fixed threshold - two maxima over
the same grid are the like-for-like pair. No conclusion in this file changes:
the largest best-cell t anywhere here is 2.4, and it belongs to the *shuffled*
market. See AGENTS.md, "Count every trial, and deflate".

## Finding 1: the asymmetry is real, and about half of it is mechanical

Median favourable minus median adverse excursion, in ATR, 15m swing levels:

| bars held | real | shuffled | distance-matched placebo |
| ---: | ---: | ---: | ---: |
| 1 | +0.021 | -0.003 | -0.005 |
| 4 | +0.031 | -0.016 | -0.012 |
| 16 | +0.083 | +0.010 | -0.012 |
| 48 | **+0.131** | **+0.075** | **-0.057** |

24,640 touches real, 26,105 shuffled, 21,110 placebo. So a swing level does
bend the path - the placebo, which is the same width at the same distance with
no level in it, bends the other way - and the shuffled market supplies rather
more than half of the 48-bar figure on its own. **Origin zones show none of
it**: +0.000 at one bar to -0.061 at 48, flat and slightly the wrong way.

The `oracle` arm, for scale: +0.126 at one bar rising to +0.615 at 48. That is
what the asymmetry looks like when you already know the touch bounced.

## Finding 2: the fade loses at the front, on seven of eight blocks

Mean R from a one-bar hold, cost charged, non-overlapping touches:

| clock | swing | origin |
| --- | ---: | ---: |
| 4h | +0.027 (t 0.4) | -0.005 (t -0.1) |
| 1h | -0.059 (t -2.0) | -0.006 (t -0.1) |
| 15m | **-0.061 (t -3.8)** | -0.038 (t -2.1) |
| 5m | **-0.055 (t -6.4)** | **-0.053 (t -5.6)** |

The shuffled arm at 15m swing is -0.016 against the real -0.061, so this part
is not geometry. The move right after a touch runs against the fade, and it
does so more reliably the faster the clock.

## Finding 3: no exit captures the asymmetry

The whole surface, real against shuffled, averaged over all 42 cells:

| clock | source | real | shuffled | best real cell | its t | at |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| 4h | swing | +0.005 | -0.106 | +0.135 | 1.2 | 2.0/1.5 | **(noise - see below)** |
| 4h | origin | -0.015 | -0.055 | +0.153 | 1.0 | 1.0/3.0 |
| 1h | swing | -0.085 | -0.073 | -0.019 | -0.5 | 2.0/0.5 |
| 1h | origin | -0.030 | -0.088 | +0.078 | 0.9 | 1.5/3.0 |
| 15m | swing | -0.040 | -0.044 | +0.043 | 1.2 | 2.0/2.0 |
| 15m | origin | -0.066 | -0.085 | -0.012 | -0.8 | 0.25/2.0 |
| 5m | swing | -0.047 | -0.054 | +0.007 | 0.5 | 0.5/3.0 |
| 5m | origin | -0.072 | -0.055 | -0.032 | -4.2 | 0.25/1.5 |

**The 4h swing row is the one cell here that was too thin to print, and it
reversed.** On 3.44 times the sample it reads real **-0.073** against shuffled
**-0.015**, with the best real cell negative and the best shuffled cell
positive - see [`deep-4h-rerun.md`](deep-4h-rerun.md). It was 213 trades. The
conclusion below is unchanged and is in fact strengthened by it.

**The surface average has no consistent sign** - real beats shuffled on five
blocks, loses on three, by between 0.004 and 0.111 R with no pattern by clock
or by level source. **The best geometry is different in all eight blocks**,
which is what a noise surface looks like; a real optimum would sit in roughly
the same place twice. The best cell's t runs from -4.2 to +1.2, and in the
delay sweep the *shuffled* market's best cell reached t = 2.4.

The time exit, which is the one exit a barrier cannot manufacture, is the
closest thing to a signal: at 48 bars with no stop, real is positive on all
fifteen clock-by-delay cells of 1h, 15m and 5m (+0.002 to +0.265) while
shuffled is negative on eleven of fifteen. Not one of them reaches t = 1.5,
and the cells are not independent of each other, so this is a direction and
not a result.

## Finding 4: a stop under one ATR cannot be measured from bars

This was found by being wrong. A symmetric quarter-ATR bracket resolved
against the fade 0.188 more often than a driftless walk would, and the reading
taken from that was that the push producing the touch had not finished - so
entering later should remove it. The sweep over entry delays of 1, 2, 4, 8 and
16 bars says otherwise:

| clock | arm | skew at 0.25 ATR, delays 1 → 16 | skew at 1.0 ATR |
| --- | --- | --- | ---: |
| 5m | real | -0.142, -0.153, -0.155, -0.154, -0.170 | +0.020 |
| 5m | shuffled | -0.105, -0.098, -0.091, -0.091, -0.087 | -0.002 |
| 15m | real | -0.188, -0.187, -0.170, -0.182, -0.189 | +0.005 |
| 15m | shuffled | -0.146, -0.152, -0.141, -0.145, -0.156 | -0.009 |

Flat across every delay, and nearly as strong in a market with no order in it.
It is the **within-bar tie rule**: at a quarter ATR one bar's range routinely
spans both barriers, this file resolves that against the trade, and the skew
is that rule firing. It vanishes by one ATR, which is where a barrier starts
to exceed a typical bar's range.

So no cell with a stop under about one ATR is a measurement of the market, and
the 5m origin block's "best cell" of 0.25/1.5 at t = -4.2 is reading the
convention. `rehung-bar-shapes-break-bar-derived-nulls` is the same lesson
from the other end: sub-bar path order is not in an OHLC row, and a test that
needs it measures whatever supplied it.

## Finding 5: the prize is the classification, not the exit

The `oracle` arm - the identical trade, taken only on touches that did bounce,
held k bars with no stop at all:

| clock | source | 1 bar | 4 bars | 16 bars | t at 4 bars |
| --- | --- | ---: | ---: | ---: | ---: |
| 4h | swing | +0.144 | +0.196 | +0.115 | 2.1 |
| 4h | origin | +0.065 | +0.197 | -0.008 | 1.9 |
| 1h | swing | +0.092 | +0.115 | +0.201 | 2.0 |
| 1h | origin | +0.084 | +0.178 | +0.070 | 2.7 |
| 15m | swing | +0.081 | **+0.277** | +0.321 | **9.7** |
| 15m | origin | +0.077 | +0.117 | +0.103 | 3.6 |
| 5m | swing | +0.062 | +0.192 | +0.289 | **11.8** |
| 5m | origin | +0.049 | +0.140 | +0.126 | 7.4 |

Positive on eight of eight blocks, significant on the six with sample, with no
stop and no target. This is look-ahead and is not a strategy. It is a **bound**,
and it is the useful number in the file: knowing which way a touch resolves is
worth +0.12 to +0.28 R at a four-bar hold, where the best exit geometry found
by sweeping 42 of them is worth +0.04 at t = 1.2 and matches a shuffled market.

**The exit is not where the edge is.** The question the levels work should have
been asking all along is whether bounce and break are separable *at the
touch* - and `levels-papers.md` already measured one feature that separates
them, the prior-test count, at a few points of bounce rate. The gap between
that and the oracle is what a classifier would have to close.

## What this closes and what it opens

**Closed:** exit geometry on level touches. 42 geometries, four clocks, two
level sources, a shuffled control per cell and a surface average - there is
nothing there, and the tight half of the grid could not have told us anything
either way.

**Also closed, by [`touch-classification.md`](touch-classification.md).** The
bounce-or-break classification was measured with nine features on three
clocks, predict-then-learn in time order. The direction is easy and worthless:
joint AUC 0.82 to 0.88, which the *shuffled* market beats on four of six
blocks, and a top quintile with a 99% bounce rate loses money on six of six.
The money itself is not predictable - every AUC on a "did the four-bar hold
pay" label lands between 0.487 and 0.508.

**And Finding 5's bound was never a target.** It averages the big bounces in
with the small, while the features that predict a bounce predict a *small*
bounce - shallow penetration means price barely entered before it turned, so
it has nowhere to travel. A classifier aimed at the bounce moves away from
that average rather than toward it. The bound a money model must be measured
against is the one computed on the money, +1.03 R here, which nothing reached
1% of. A bound and a model have to share a label.

## Reproducing

    .venv/bin/python research/ideas/excursion.py
    .venv/bin/python research/ideas/excursion.py delay

About twenty minutes and ten minutes, four clocks and two catalogues.
