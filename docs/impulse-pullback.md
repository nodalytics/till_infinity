# The H4 impulse-imbalance pullback, built both ways

**Measured 2026-12-13 on `nautilus_trader` 1.231.** Rule
[`strategies/impulse_pullback.py`](../till_infinity/strategies/impulse_pullback.py),
harness [`scripts/impulse-pullback.py`](../scripts/impulse-pullback.py), run on the
research machine over 600,000 five-minute bars a feed.

**Verdict: registered, not promoted, and nothing allocated.** The build is here so the
rule can be measured in the shape it would trade in. The one control that decides it -
a distance-matched placebo - is **not** in this build, and
`quant-research/research/docs/impulse-imbalance-pullback.md` has already run it and
refuted the midpoint on both feeds.

## The two arms

Both share the detector: on H4 candles, range `>= 1.0 x ATR(i-1)` Wilder, close in the
outer third, and an imbalance the same way (`low[i] > high[i-2]` up, mirrored down).
Stop and target are both `STOP_MULT x ATR(i-1)` from the fill - 1.0 on EURUSD, 2.0 on
gold - so the geometry is 1:1 and the gross break-even win rate is 50%. Time exit 30
candles.

| arm | `entry` | where it fills |
|---|---|---|
| **A** | `market` | the close of the **first five-minute bar** of candle `i+1` |
| **B** | `midpoint` | a limit at `(high[i] + low[i]) / 2`, live from that same bar, valid 30 candles |

## Both arms, per feed

Gross R a trade, cost shown separately and charged per trade over that trade's own stop
distance. `years +` counts years whose total R is positive, over years with a trade.

**EURUSD**, 2018-10-23 to 2026-11-12, 532 signals:

| arm | n | R | t | win% | cost R | net R | years + |
|---|---:|---:|---:|---:|---:|---:|---:|
| market | 532 | +0.0335 | +0.77 | 51.7 | 0.0445 | **-0.0111** | 5/9 |
| midpoint | 461 | **+0.1681** | +3.66 | 58.4 | 0.0444 | **+0.1237** | 8/9 |
| market, mirrored | 532 | -0.0350 | -0.81 | 48.3 | 0.0445 | -0.0795 | 4/9 |
| midpoint, mirrored | 475 | -0.0751 | -1.63 | 46.3 | 0.0446 | -0.1198 | 3/9 |
| market, serial | 510 | +0.0271 | +0.61 | 51.4 | 0.0448 | -0.0177 | 5/9 |
| midpoint, serial | 449 | +0.1726 | +3.71 | 58.6 | 0.0446 | +0.1280 | 8/9 |

**GOLD**, 2018-05-08 to 2026-11-12, 560 signals:

| arm | n | R | t | win% | cost R | net R | years + |
|---|---:|---:|---:|---:|---:|---:|---:|
| market | 559 | **+0.1529** | +3.71 | 57.8 | 0.0332 | **+0.1198** | 8/9 |
| midpoint | 487 | **+0.1496** | +3.38 | 57.3 | 0.0326 | **+0.1170** | 8/9 |
| market, mirrored | 559 | -0.1646 | -3.94 | 42.0 | 0.0332 | -0.1978 | 1/9 |
| midpoint, mirrored | 498 | -0.1262 | -2.86 | 44.2 | 0.0331 | -0.1593 | 2/9 |
| market, serial | 456 | +0.1490 | +3.27 | 57.7 | 0.0332 | +0.1157 | 8/9 |
| midpoint, serial | 407 | +0.1517 | +3.13 | 57.5 | 0.0320 | +0.1196 | 8/9 |

One gold position of 560 was still open at the last bar and is dropped rather than closed
by `on_stop` and counted as a trade, which is why the market arm reads n 559.

**The two feeds the claim did not name**, through the same code and the same window:

| feed | arm | n | R | t | win% | cost R | net R | years + |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| AUDUSD | market | 500 | +0.0436 | +0.97 | 52.2 | 0.0485 | -0.0049 | 5/9 |
| AUDUSD | midpoint | 441 | +0.0574 | +1.21 | 52.8 | 0.0481 | +0.0093 | 7/9 |
| GBPUSD | market | 580 | -0.0464 | -1.12 | 47.8 | 0.0311 | -0.0774 | 3/9 |
| GBPUSD | midpoint | 523 | +0.0145 | +0.33 | 50.9 | 0.0309 | -0.0164 | 5/9 |

No arm on either feed reaches t 1.3, and three of the four lose money net. **The instrument axis is a
selection this build inherits and cannot undo**: the two feeds the claim names are the
panel's top two, exactly as the independent study found.

## Did the limit beat the market order?

**On EURUSD yes, on gold no, and the split is the finding.**

| feed | arm B - arm A | what it says |
|---|---:|---|
| EURUSD | **+0.1346** | the retrace is almost the whole of it; arm A does not clear cost |
| GOLD | **-0.0033** | the midpoint, the limit and the 120-hour validity are worth nothing, or slightly less |
| AUDUSD | +0.0138 | neither arm reaches t 1.3 |
| GBPUSD | +0.0609 | lifts a losing arm to a flat one, still negative net |

The brief for this build stated that arm A is the arm carrying the return. That is true
of gold - where it is now the *better* arm by 0.0033 - and **false of EURUSD**, where the
limit is the only thing standing between the rule and nothing. The independent study
measured the same split: its market arm read +0.1498 on gold against the full rule's
+0.1548, and +0.0464 on EURUSD against +0.1963.

**So there is no "the" entry for this rule.** On gold the published apparatus - the
midpoint, the resting limit, the 120-hour validity - can be deleted at no cost, and on
EURUSD deleting it removes the entire result. A rule whose essential mechanism changes
with the instrument is two rules sharing a detector, and neither has been shown to be
more than its geometry.

## Against the independent study, which used its own harness and its own store

| | the study | this backtest |
|---|---:|---:|
| EURUSD signals | 66 a year over 8.1 years, so about 535 | **532** |
| EURUSD arm B | +0.1963 (n 438, t 4.16) | +0.1681 (n 461, t 3.66) |
| EURUSD arm A | +0.0464 | +0.0335 (t +0.77) |
| GOLD arm B | +0.1548 (n 457, t 3.42) | +0.1496 (n 487, t 3.38) |
| GOLD arm A | +0.1498 | +0.1529 (t +3.71) |
| EURUSD cost | 0.0445 R | 0.0445 R |
| GOLD cost | 0.0309 R | 0.0332 R |

The detector agrees to within 1% on the signal count and the cost agrees to four
decimals on EURUSD, which is the cross-check that matters: two independently written
detectors over two different code paths find the same events. The arm B means differ by
0.028 on EURUSD and 0.005 on gold - this build enters one five-minute bar later than the
specification's "open of candle `i+1`", resolves barriers on the engine's own bar
execution rather than on a hand-written path, and seeds the Wilder ATR with the
framework's convention rather than `mean(tr[1..14])`, which moves 14 of 12,959 candles.

## The mirror check, and what its residual is

`real + mirror` is the same fills with the barriers swapped. On a 1:1 geometry it must
read zero; what is left is the accounting's own side.

| feed | arm | real + mirror | measured attribution |
|---|---|---:|---|
| EURUSD | market | **-0.0016** | 532 pairs share every fill; **2 did not cancel**, worst -0.656 R |
| GOLD | market | **-0.0117** | 559 pairs share every fill; **9 did not cancel**, worst -2.304 R |
| EURUSD | midpoint | +0.0929 | unpaired: n 461 against 475 |
| GOLD | midpoint | +0.0234 | unpaired: n 487 against 498 |

The study's own reading was **+0.0000 on gold and -0.0228 on EURUSD** - the same order of
magnitude from independently written code.

**Both residuals are now fully accounted for, and by one mechanism.** Every long/short pair
on both feeds fills at the identical price, so the entry carries no side at all; the whole
residual is the small number of pairs where **one five-minute bar held both barriers**. The
engine walks such a bar in one order for either side, so the long and the short cannot both
lose the race, and the pair cannot cancel. Two of 532 on EURUSD and nine of 559 on gold -
0.4% and 1.6% of trades - and the per-trade averages those produce are -0.0016 and -0.0117.

That is the strongest statement this build can make about its own accounting: the
measurement carries no side of its own beyond an intrabar tie whose frequency and worst
case are both named. It is not free of the tie, and a finer clock would shrink it further.

**Arm B's mirror is not a strict mirror and the table says so.** A sell limit cannot rest
below the market, so the mirrored arm reflects the level about the signal candle's close -
it holds the distance and flips the side. The fills therefore differ, `n` differs, and the
number prices a reflected level rather than the accounting. Only arm A's mirror is the
fill-identical check.

## Cost

Charged as `round trip / this trade's own stop distance`, from recorded quoted round trips
in price: EURUSD 0.00011 and gold 0.59, the pessimistic of two snapshots that disagree by
1.4x and 3.7x. **The stored spread column is in points, not price**, and this desk has
measured it unusable as a level, so it is not read.

That is 0.0445 R on EURUSD and 0.0331 R on gold - 20 to 40 times cheaper in R than the
same spread at fifteen minutes, which is the whole reason an H4 rule can clear cost here.
**The in-process cost gate did not run in this measurement**: the harness feeds bars only,
so `cache.quote_tick` is empty and `_too_dear` counted every signal as unquoted and let it
through. Cost is therefore charged post-hoc, exactly as the study charged it, and the
gate's own refusal rate on this rule is unmeasured.

## What had to be fixed before any of these numbers meant anything

Three defects, every one found by counting what the venue refused rather than by reading a
P&L. All three moved arm B and none moved arm A, which is the asymmetry to keep in mind: the
arm carrying the claim is the arm with a resting order, and a resting order is what the
engine models worst.

**A stop already through the market is rejected, and takes its target with it.** A midpoint
limit can rest for hours and then be taken by a bar that keeps going, so by the time the
bracket's children reach the venue the stop is behind the market:
`STOP_MARKET SELL order stop px of 1.16381 was in the market: bid=1.16356, ask=1.16611`.
The one-updates-the-other contingency then rejects the target as well, and the position
holds **no barrier at all**. A market entry cannot reach this, its stop being a full ATR
from a price the order has just filled at - 4 of 461 midpoint entries on EURUSD against 0
of 532 market entries. `on_order_rejected` now flattens the position on the bar the
refusal arrives, which is what a live desk must do and is also the right accounting: the
stop was breached, so the trade was over.

**The fill model caps a limit order at the bar's volume, and this feed's volume column is a
count of quotes.** It is non-zero on every bar, which is why nothing looks wrong, and it
goes as low as 8 - so a 10,000-unit limit could fill 8 units, leaving a position below the
venue's own minimum trade size that no reduce-only order can close
(`quantity 8 invalid (< minimum trade size of 1000)`). The harness now replaces every
bar's volume with a constant at the instrument's size precision. Modelling fill size off a
quote count is not a conservative choice, it is an arbitrary one.

**A position the rule never closed is not one of its trades.** `on_stop` flattens whatever
is still open at the last bar, so a stranded position opened in 2020 reads as a six-year
trade and swamps the variance of everything around it. `harvest` now drops any position
held past the rule's own time exit and reports the count; it is 0 on every arm since the
volume fix, and the dropped-count line is kept so a future run cannot hide one.

### What the three were worth, measured on the arm they touch

| EURUSD, arm B | n | mean R | t |
|---|---:|---:|---:|
| naked positions left to the time exit | 461 | +0.1623 | +3.11 |
| flattened, with the volume cap still in | 461 | +0.1974 | +2.01 |
| flattened, volume cap removed - **the run reported above** | 461 | +0.1681 | +3.66 |

The claim is about 0.14 R and three defensible-looking handlings of one venue refusal span
0.035 R of it, with t moving from 2.01 to 3.71. That spread is not evidence for or against
the rule; it is the reason a backtest of a resting order has to count refusals before it
reports a mean.

## Why the engine is fed five-minute bars

**An H4 bar cannot order a limit touch against its own extreme.** The study measured the
two defensible candle conventions at -0.075 and +0.095 R a trade on EURUSD - a band of
0.17 R around a 0.14 R claim - and the optimistic one paid **+0.103 R a trade on a
driftless walk** where the path answer was +0.011.

So the rule takes the **fill** clock as its `bar_type` and rolls H4 candles up itself,
and `_clock_declines` refuses a bar coarser than `signal_seconds // 16` - 15 minutes for
H4. A rule handed a 4-hour bar stops at `on_start` with the reason in the log rather than
running and measuring its own fill rule. AGENTS.md records that every rule in
`strategies/` decides in `on_bar` and so fills at the deciding bar's price; this rule's
deciding bar is five minutes wide instead of four hours.

Arm A therefore fills one five-minute bar **after** the open the specification names,
which is conservative rather than generous: there is no lookahead in it, and the residual
ambiguity is 1/48 of the window the conventions span.

## Does H4 fit the desk's clock?

**Yes, but only as a fine-clock desk, never as a 4h desk.**

| question | answer |
|---|---|
| Can a desk run at 4h? | Yes - `node/desks.SPECS` has `4h`. **This rule refuses it**, for the 0.17 R reason above |
| What does it run as? | `TRADING_INTERVALS=5m` (or `15m`) with `TRADING_STRATEGIES_5M=impulse_pullback`; the H4 signal is aggregated inside the rule from one subscription |
| Is it feedable? | Yes. Its required fields are `instrument_id`, `bar_type` and `trade_size`, all three in `desks.SUPPLIED`, so `desks.unfed()` does not name it - unlike `impulse`, which wants a `slow_bar_type` nothing writes |
| What does it cost the desk budget? | `desks.cost_of("5m")` is 3 against a 15m desk's 1. **15m also clears the guard**, so 15m is the cheaper production clock and 5m is the measurement clock |
| Warm-up from cold | 15 H4 candles, about 2.5 days. It subscribes rather than requesting history, so `armed=0` for two days after a deploy is expected |
| Can the production catalogue measure it? | **No.** 76 days at 66 signals a year is about 14 signals a feed. This rule can only be measured against the deep five-minute store |

## Judged marginally against the book

`impulse` is the nearest sibling already in `LEAVES`, and it is a different rule: a
15-minute move against a frozen HAR forecast out of a four-hour squeeze, entered at
market, **exited on a clock with no stop and no target**. This one is an H4 range-to-ATR
shape with an imbalance condition, entered with the move, exited on 1:1 barriers the venue
holds. The detectors share only the word "impulse", and `impulse` cannot be fed on this
node anyway.

`origins` is the other direction: it rests a limit at a displacement origin and trades
**toward** it, and `research/docs/fade-to-origin.md` found that family loses on the entry.
`breakout` and `structure_break` are the continuation rules already here.

**What is not measured is the correlation.** This rule's marginal contribution to the book
has not been computed, so "it adds" is not claimed. `desks.rules()` still defaults to
`("zones",)` and this entry sits in the unmeasured block of `LEAVES`.

## What this build does not establish

1. **The distance-matched placebo is missing, and it is the decisive control.** The study
   ran it: a sham level at the same distance distribution earned **+0.150 of gold's
   +0.155** (paired t -0.30) and **+0.129 of EURUSD's +0.196** (paired t +1.39). So arm
   B's +0.1681 here is about two thirds a distance effect, and gold's midpoint carries
   nothing measurable. Reproducing that control inside this engine is the next step and
   this PR does not take it.
2. **The twin is missing.** The study's block-shuffled twin put real minus twin at +2.0 to
   +2.6 sigma, with the twin's best of sixteen seeds reaching +0.128 on gold and +0.137 on
   EURUSD - which is the draw a best-of-N has to beat.
3. **Direction is one-sided on gold** in the study: long +0.231 (t 3.79) against short
   +0.063 (t 0.93). This build does not split the sides.
4. **No trial count is deflated here.** The thresholds are the specification's, taken as
   handed over, and no sweep was run in this engine.
5. **The cost gate's own refusal rate is unmeasured.** `_too_dear` compares the round trip
   to the stop, but the harness feeds bars only, so `cache.quote_tick` is empty and the
   gate let all 2,172 signals through - `unquoted` equals `signals` in every arm. Cost is
   charged post-hoc, exactly as the study charged it. On a live desk the gate has quotes
   and will refuse some of these, and how many is not known from this run.

## Recommendation

**Do not allocate.** Keep the rule registered and unpromoted.

If the question is which form would be run were any of it run, it is **gold, arm A**:
market entry, 2-ATR barriers, +0.1529 gross at t +3.71 and +0.1198 net of a measured cost,
8 of 9 years positive - and the midpoint now *subtracts* 0.0033 from it, so the limit, the
midpoint and the 120-hour wait can all go. That is the simplest form of the rule and the
only one needing none of the published apparatus. EURUSD survives only through arm B,
which is the arm the study's placebo took two thirds of, and it does not clear cost
without the limit.

What this build adds over the study is narrower and worth keeping. The rule runs in the
shape it would trade in, the barriers are the venue's own through `order_factory.bracket()`
rather than hand-submitted reduce-only legs, and **every refused leg is counted** - which
is what found the three defects above. Counting them was not a formality: the arm the claim
rests on moved 0.035 R, a quarter of the effect, across three handlings of one rejection,
and a run that crashed on the second feed still reported itself finished. The accounting
now carries no side beyond an intrabar tie of known size. That is the part the study's own
harness could not say, and it is the part worth keeping if the rule is ever re-examined.
