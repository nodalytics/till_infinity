# Impulse plus imbalance: continuation after a return to the gap does not clear cost

**Status: measured, negative.** Harness `research/ideas/impulse_imbalance.py`, run on the lab 2026-12-03.

## Claim, written before computing

After an impulse leaves an unfilled three-candle gap, price returns to the gap and the trade is **in the
impulse's direction** (continuation, not fade). Cause named: the impulse is a participant moving size quickly,
the gap is the liquidity skipped, the return fills it before the move resumes.

Gap definition (exact): candle `i` low above candle `i-2` high (bullish), or candle `i` high below candle `i-2`
low (bearish). The impulse is candle `i-1`, body at least 0.65 of range and range at least 1.5 units; the unit is
the mean true range over bars `i-16..i-3`.

## Method

* The gap is registered when candle `i` closes and carried forward by the harness itself. No unfilled-gap helper
  is used, so a gap that later fills was still a live candidate (`open-gap-filters-are-lookahead`).
* Limit at the near edge, live for `H` bars; open-through fills at the open. Stop 1 unit, target 2, exit 96 bars
  after the fill. Fill bar credits only the stop; a bar spanning both counts the stop. A walk's break-even win
  rate is 1/3.
* Placebo B (primary): a same-side impulse with **no gap**, the order at the same distance from the close in
  units. Placebo A: a random same-hour bar at the same distance. Direction-shuffled twin: the real fills with a
  random side, 200 draws.
* Cost: the terminal's quoted round trip per feed (`research/harness/venue.quoted`, a point-in-time quote taken
  at run time) over the unit, against the 10% of target gate. The per-bar `spread` column is not used.
* Standard errors are shown iid and day-blocked.
* Timing: trades are mapped by bar index. A prefix audit (events on the first 70% equal the full series' events
  inside it, and the unit series equal) **ran on every feed and passed** (1,649 to 1,774 events identical). Fills
  read only bars after the formation bar.

**Window and feeds.** The lab's deep 15m cache, last 60,000 bars per feed (about 2.3 years; BTCUSD 1.7 years,
from 2025-02-18). EURUSD, GBPUSD, USDJPY, AUDUSD, USDCAD, XAUUSD, BTCUSD. This is not the 76-day local catalogue,
which could not give 50 trades per feed at these settings with any margin; the lab cache can.

## Variant count

**28 cells**: 7 feeds x gap floor G in (0.10, 0.25 units) x reach H in (24, 96 bars). Timeframe 15m only. The
impulse floor, body share, stop, target and hold were fixed, not swept. Primary: G=0.25, H=96. Placebo arms and
the 200 twin draws are controls, not variants. Deflate any Sharpe against 28.

## Event rate

39.7 to 42.1 candidates per 1,000 bars on every feed at G=0.25 (about 2,400 per feed), fills 91-93% at H=96.
Rate is not the constraint; 50 trades is cleared 40-fold. The binding constraint is cost.

## Result, primary cell (G=0.25, H=96), gross R unless stated

| feed | n | mean R | placebo B | real - B (z) | real - A (z) | net R | cost % of target | trades inside 10% gate |
|---|--:|--:|--:|--:|--:|--:|--:|--:|
| EURUSD | 2214 | +0.062 | +0.010 | +0.053 (+0.90) | +0.092 (+2.20) | -0.185 | 11.3 | 40% |
| GBPUSD | 2232 | -0.013 | +0.024 | -0.038 (-0.66) | +0.001 (+0.03) | -0.238 | 10.3 | 47% |
| USDJPY | 2169 | +0.017 | -0.046 | +0.063 (+1.03) | +0.033 (+0.72) | -0.094 | 4.9 | 93% |
| AUDUSD | 2211 | +0.014 | -0.026 | +0.041 (+0.71) | +0.046 (+1.04) | -0.156 | 8.2 | 73% |
| USDCAD | 2316 | -0.056 | -0.029 | -0.026 (-0.48) | -0.044 (-1.07) | -0.282 | 10.8 | 43% |
| XAUUSD | 2266 | -0.003 | -0.017 | +0.014 (+0.25) | +0.032 (+0.75) | -0.045 | 1.7 | 100% |
| BTCUSD | 2281 | +0.011 | -0.058 | +0.069 (+1.19) | +0.065 (+1.59) | -0.108 | 4.8 | 89% |

Standard error of a mean is about 0.030 R per feed (day-blocked 0.028-0.032, so clustering barely moves the real
arm). Placebo B's day-blocked error is about 0.05, well above its iid 0.03, because the matched pool is small
and bars are reused; the z in the table uses the day-blocked values.

**Keep bar (50+ trades, net mean R above zero, beats placebo B at z above 2): failed on all seven feeds.** All 28
cells have a negative net mean (-0.04 to -0.28). Gross, only EURUSD is nominally positive at z about 2 (+0.062),
and it does not beat placebo B (z +0.90), which is the finding of `a-return-rate-is-geometry` again.

## The direction was not supported

Twin on the same fills, primary cell: real side against opposite side (a fade at the same edge):
EURUSD +0.062 / +0.065, GBPUSD -0.013 / +0.078, USDJPY +0.018 / -0.011, AUDUSD +0.015 / +0.076,
USDCAD -0.055 / +0.118, XAUUSD -0.003 / +0.087, BTCUSD +0.011 / +0.012. The continuation side is not better than
a random side on any feed, and on four it is worse than the opposite side. That is observed in a cell that was
not the claim, so it is a lead for a different claim (a gap edge as a fade level), not a finding, and it carries
28 trials of selection. It would need its own pre-statement and cost.

## Cost

At a 1-unit stop the round trip is 0.034 R (XAUUSD) to 0.226 R (EURUSD). EURUSD, GBPUSD and USDCAD sit above or
at the 10% gate on the median trade (11.3, 10.3, 10.8%), so they would not pass the desk's gate even with a gross
edge. The quote is one reading at run time, not a distribution over the sample.

## Overlap with displacement origins

On the primary cell, 19.5% to 20.6% of gap-events have their impulse candle inside a same-direction displacement
push (`origin_returns.origins`), against 4.1% to 5.5% for gap-free impulses of the same class: the gap selects
origin-like impulses at about four times the chance rate. In the other direction, 48% to 60% of displacement
origins contain a same-direction gap impulse in their push. So these are largely **overlapping events under two
names** from the origin side, though most gap events (about 80%) are not origins. Whatever one returns, the other
largely shares; this adds no independent evidence.

## Where the test goes blind

Per-feed SE is 0.03 R, so a gross effect below about 0.06 R is not separable from zero on one feed. The real-arm
effects seen (up to +0.06) are inside that, but the **net** deficit (0.04 to 0.28 R) is many standard errors from
zero, so the verdict does not rest on power. What this does not test: other stop/target multiples, impulse
floors, higher timeframes, entry on partial fill of the gap, or any filter. The unfiltered base rule is the
only thing screened; a filter would be a separate candidate with its own trial count.
