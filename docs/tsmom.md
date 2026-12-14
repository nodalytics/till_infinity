# TSMOM 7/14/30 on crypto CFDs: financing takes a third of it and the t falls under two

**Measured 2026-12-13.** Harness [`tsmom.py`](tsmom.py), which imports the
rule's own `Tsmom.read`, so the signal measured here is the signal that trades.
Rule in [`till_infinity/strategies/tsmom.py`](../till_infinity/strategies/tsmom.py).

The published claim is `quant-research/research/docs/published-crypto-rules.md`
(PR #25, **open, not merged** at the time of writing): **+13.03 bps a
basket-day, t +2.32** on a twelve-name perp basket, +13.59 at t +2.48 on four
MT5 crypto CFDs. **Every number in it is spread-only.** This document adds the
financing, which it has to, because the rule holds for days.

## Recommendation: listed, not armed

`tsmom` is in `LEAVES`, so `TRADING_STRATEGIES` can name it and a forward
record can be taken. It is **not** in the traded book, and
`desks.rules()` still defaults to `("zones",)`. Three readings decide that, and
all three are below:

1. Financing takes **30% to 38%** of the edge the spread leaves, and the net
   **t is +1.54**.
2. **BTCUSD alone does not clear**: +4.04 bps a basket-day at t +0.79, because
   it pays the higher rate and earns the smaller gross.
3. Over the **last four years** the net is **+1.65 bps a basket-day at t
   +0.29**, where buy-and-hold on the same two feeds nets +7.09 at Sharpe 0.48.

## The financing, from the broker's own instrument data

`swap_mode` **5** on both feeds, which is `SYMBOL_SWAP_MODE_INTEREST_CURRENT`:
the figure is an **annual percentage of the current price**, so a night costs
`price * swap / 100 / 365`. Read from `symbol_info` on **2026-11-29**:

| feed | `swap_long` | `swap_short` | `swap_mode` | `swap_rollover3days` | a night costs |
|---|---|---|---|---|---|
| BTCUSD | **-20.0** | **-20.0** | 5 | 1 (Monday) | **5.48 bps** |
| ETHUSD | **-15.0** | **-15.0** | 5 | 1 (Monday) | **4.11 bps** |

- **Both sides are charged, equally**, so no direction earns the carry back and
  a long/short basket is not carry-neutral. Corroborated independently by
  `quant-research/research/docs/carrying-cost.md`, which measured BTC at -20%
  on both sides from **the broker's own deal history** on 2026-09-20, and by
  `till_infinity` commit `251952a7` of the same date.
- **A fresh read was not available.** The bridge was not serving on 2026-12-13
  (its MT5 initialisation never completed), and a read against production is
  gated. The figures above are the broker's own, two weeks old, and
  re-measured twice at three months' distance without moving.
- **`swap_rollover3days` is 1, not 7.** `facts/swap.py` reads 7 as "no triple
  day" and treats a 24/7 symbol that way. These two declare **Monday**, so if
  the feed also rolls at the weekend the week charges **nine** nights and not
  seven. Which it is is unmeasured, so every table below runs both.
- **The convention is 365.** `facts/swap.py` divides by 365; a neighbouring
  project divides by 360, which is 1.4% dearer. Immaterial here, and named so
  the two are not read as disagreeing about the rate.

## Set against the edge

Equal-weight BTCUSD and ETHUSD, the span matched to the published claim's own
2,675 days. The weight is the mean of the 7/14/30-day return signs, read at a
bar's close and held over the next bar, so no bar is read before it closes:

| | bps a basket-day | t | Sharpe |
|---|---|---|---|
| gross | **+12.73** | **+2.38** | 0.89 |
| less spread, 4.51 and 6.70 bps a round trip | +11.71 | - | - |
| **less financing, 7 nights a week** | **+8.25** | **+1.54** | 0.57 |
| less financing, 9 nights a week | +7.26 | +1.36 | 0.51 |
| buy and hold, net of its own financing | +10.21 | - | 0.55 |

- **The gross reproduces the published claim on a basket it did not use**:
  +12.73 at t +2.38 here against +13.59 at t +2.48 on four names. Two feeds,
  not four, and the same answer.
- **Financing is 3.46 bps a basket-day**, which is 4.795 bps a night on a full
  unit at the two feeds' mean rate, times the rule's own mean exposure of
  **0.721**. It takes 30% of what the spread leaves, and 38% at nine nights.
- **The spread is the small cost here, and this is where the published claim's
  worry was.** 1.02 bps a basket-day against financing's 3.46: financing is
  **3.4x the spread**, and it is the cost the published figures omit entirely.
- **Net of financing the rule's Sharpe passes buy-and-hold, 0.57 to 0.55** -
  the only one of the published claim's three objections that this venue
  answers, and it is answered by long-only paying *more* carry (a full unit
  against 0.721), not by the rule earning more. It still earns less in bps.

## The realised hold, which is what sets the number of nights

| | |
|---|---|
| mean run of the weight's **sign** | **8.25 days** |
| mean run of the **weight** | 3.19 days |
| mean \|weight\| | **0.721** |
| gross a hold | **+105 bps** |
| round trips a feed a day | 0.19 |

- **8.25 days is the hold that pays financing**, and it is what makes carry
  3.4x the spread: a rule costed once per trade pays the spread once and the
  swap eight times.
- **The weight changes more often than the sign does**, every 3.19 days, and
  each change is a close and a re-open. Turnover is therefore
  `|held| + |wanted|` and not `|difference|`, which is why the spread above is
  1.02 and not the 0.67 a partial reduce would cost. The extra 0.35 bps a day
  buys not sending a hand-built partial reduce, 217 of 302 of which were
  refused once.
- **The fractional weight is the carry decision.** Replacing the mean of three
  signs with its own sign reads the same gross, +12.79 against +12.73, and
  carries `|weight| = 1` instead of 0.721 - so it pays 4.79 bps a day instead
  of 3.46 and nets +7.32 instead of +8.25. Same edge, 39% more notional.

## Per feed, where the basket stops being one answer

| feed | gross | t | financing | net, 7/week | t | buy and hold, net |
|---|---|---|---|---|---|---|
| BTCUSD | +8.85 | +1.72 | -3.94 | **+4.04** | **+0.79** | +7.36 |
| ETHUSD | +16.61 | +2.46 | -2.97 | **+12.46** | **+1.84** | +13.07 |

**The basket is carried by ETHUSD.** BTCUSD earns the smaller gross and pays
the larger rate - 20% a year against 15% - so financing takes **49%** of what
its spread leaves, against ETHUSD's 19%. Neither feed's net clears t 2, and
buy-and-hold nets more than the rule does on both.

## The decay, which financing makes worse rather than causes

| span | gross | t | net, 7/week | t | buy and hold, net |
|---|---|---|---|---|---|
| 2015-08 to 2026-09 (3,953 days) | +23.18 | +4.57 | +18.74 | +3.69 | +22.89 |
| 2019-05 to 2026-09 (2,644 days) | +12.73 | +2.38 | +8.25 | +1.54 | +10.21 |
| **2022-09 to 2026-09 (1,430 days)** | **+6.18** | **+1.07** | **+1.65** | **+0.29** | **+7.09** |

The published claim records a 2 to 3.5x decay and no second half clearing t 2.
The same decay is here, and **financing turns the recent window from a thin
positive into nothing**: 68% of the edge at seven nights a week, 87% at nine.
The longest span is the only one that clears, and **14% of its bars are BTC
under $1,000** - a regime this venue's own BTCUSD feed claims back to a
$0.83 bar in 2011, which is a reconstruction and not a quote
(`the-oldest-bar-is-not-where-the-data-starts`).

## The control, on the same detector

| span | real | twin mean | twin sd | real, in twin sd | twin's own best |
|---|---|---|---|---|---|
| 2015-08 to 2026-09 | +23.18 | +8.56 | 4.03 | **+3.6** | +15.42 |
| 2019-05 to 2026-09 | +12.73 | +0.36 | 3.13 | **+4.0** | +4.57 |

Block-7 shuffles of each feed's own open-to-open steps, eight seeds, the block
length set to the 8.25-day hold so no pair the rule trades survives a boundary.
The gross is real. **The twin says nothing about whether it is payable**, which
is the whole subject above: the twin is not charged financing either.

## The clock fits the desk, which was not obvious

A daily desk is runnable today, with no change to the wiring:

| | |
|---|---|
| `desks.spec_for("1d")` | `1-DAY` |
| `adapters/mt5/data.TIMEFRAMES` | `1-DAY` to `D1`, served |
| `desks.cost_of("1d")` | **0.0104** of a 15m desk |
| scoping | `Leaf(clocks=("1d",), symbols=(...))` in `strategies/_leaves.py` |

- **A daily desk is nearly free against the ceiling**, 1/96th of a 15m one,
  because the gates and the proposal run once a bar.
- **A `1d` clock is a new clock on this desk**, which runs 15m today. The rule
  declares it as `clocks=("1d",)` on its leaf.
  One desk per interval, so adding it adds desks for every rule named in
  `TRADING_STRATEGIES_1D` and nothing else - the per-clock scoping is what
  makes that safe.
- **MT5's D1 bar is the server's day, not UTC.** The measurement above is on
  UTC days from the cached broker store. A live daily desk would read the
  broker's own day boundary, which is not the one measured, and the
  difference is unmeasured.
- **It cannot fire for 30 days from cold** without history, which is why
  `warm_bars` defaults to 90 and the rule requests bars at start-up.

## What is not measured here

- **SOLUSD and BNBUSD are not in the basket.** BNBUSD's round trip is 19.18
  bps against this rule's 10.5 bps gate and it is excluded on cost. SOLUSD has
  no recorded quote anywhere, so its cost is a band and not a number; its
  financing *is* recorded, at -15% a year on both sides. Neither has cached
  daily history on this disk, so neither was run.
- **The published twelve-name basket cannot be run here at all.** At least five
  of its names have no feed on this venue. This is two names, and it is not the
  basket the claim is about.
- **The swap rate is today's, charged over eleven years.** The broker serves
  only its current swap; its historical rates are not available, which is the
  same limitation `quant-research/research/docs/carry.md` records for FX.
- **Nothing is charged for the financing a weekend holds across**, beyond the
  seven-or-nine-night range above, and nothing for a swap-rate change.
- **`risk/guard.py::_swap_refusal` already prices this at runtime and has no
  production caller.** Wiring it is the change that would let any rule refuse a
  hold on carry rather than leaving it to a document.
