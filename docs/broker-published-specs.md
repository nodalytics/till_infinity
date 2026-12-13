# What the broker publishes

Deriv's own instrument tables, harvested 2026-12-13. **This is not
[venue.md](venue.md).** That file holds numbers read off the live account and
is the authority whenever the two disagree; this one holds what the broker
advertises, which is what you have when the terminal is down - as it was when
this was written, and when the silver question below had to be answered anyway.

Deriv's footnote, on every table, verbatim:

> Information is based on most recent available trading data and may not
> represent today's trading conditions. Offerings can differ by trade scenario.

The forex page adds "Offerings can differ by location, jurisdiction, and trade
scenario." So treat a spread here as an **optimistic floor**, never a quote.

## The finding that matters most

**Every traded class has a micro contract, and nobody here knew.** The micro is
not a smaller minimum lot - it is a smaller *contract*, so the smallest ticket
shrinks by the ratio of the two contract sizes:

| | contract | min size | smallest ticket | min spread |
|---|---:|---:|---:|---:|
| XAGUSD | 5,000 | 0.01 | **50 oz** | 0.030 |
| XAGUSDmicro | **50** | 0.01 | **0.5 oz** | 0.035 |
| XAUUSD | 100 | 0.01 | 1 oz | 0.16 |
| XAUUSDmicro | **1** | 0.1 | **0.1 oz** | 0.27 |
| EURUSD | 100,000 | 0.01 | 1,000 units | 0.00007 |
| EURUSDmicro | **1,000** | 0.1 | **100 units** | 0.00007 |

A micro costs more per round trip - silver's floor goes 0.030 to 0.035, 17%
worse, and gold's 0.16 to 0.27, 69% worse - so **a micro buys access, not
value.** Measured on the impulse pullback, silver's net fell from +0.0315 R
(t +0.85) to +0.0162 R (t +0.44) on the micro contract: the ticket got 100x
smaller and the edge roughly halved.

### What that does to a small account

The impulse pullback on silver, 709 trades, 2015 to Nov 2026, spread charged
per trade, no compounding and no swap:

| ticket | worst trade | $50 | $100 | $500 |
|---|---:|---|---|---|
| 50 oz (standard) | **-$293.40** | **ruined, trade 16** | **ruined, trade 33** | survived, low $234.60 |
| 0.5 oz (micro) | -$2.94 | $75.69, low $46.65 | $125.69, low $96.65 | $525.69 |

**Leverage is not the lever.** At 1:800 a 50-oz silver ticket needs $3.43 of
margin, so a $50 account can open the trade it cannot survive. The binding
constraint is `stop x contract size`, and leverage appears nowhere in it.

Silver's 2-ATR stop is a median 0.4300 and was 1.9800 in Nov 2026, so one
standard ticket risks $21.50 to $99 whatever the balance says.

## Metals, all 17 rows

Source: <https://deriv.com/markets/commodities/>. Hours H1 = Sun 23:10 - Fri
21:45 GMT, daily break 21:59 - 23:05.

| instrument | contract | base | min size | vol limit | min spread | target % | max leverage | margin % | swap long | swap short |
|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|
| XAUUSD | 100 | XAU | 0.01 | 30 | 0.16 | 0.00% | 1:800 | 0.13% | -45.00 | 20.00 |
| XAUUSDmicro | 1 | XAU | 0.1 | 100 | 0.27 | 0.01% | 1:800 | 0.13% | -45.00 | 20.00 |
| XAUEUR | 100 | XAU | 0.01 | 10 | 0.36 | 0.01% | 1:500 | 0.20% | -33.14 | 18.47 |
| XAGUSD | 5000 | XAG | 0.01 | 15 | 0.03 | 0.07% | 1:800 | 0.13% | -7.65 | 1.97 |
| XAGUSDmicro | 50 | XAG | 0.01 | 30 | 0.035 | 0.08% | 1:800 | 0.13% | -7.65 | 1.97 |
| XAGEUR | 5000 | XAG | 0.01 | 10 | 0.034 | 0.11% | 1:500 | 0.20% | -3.12 | 1.26 |
| XPTUSD | 100 | XPT | 0.01 | 10 | 0.68 | 0.09% | 1:500 | 0.20% | -12.88 | -13.33 |
| XPDUSD | 100 | XPD | 0.01 | 10 | 3.8 | 0.40% | 1:500 | 0.20% | -10.16 | -7.84 |
| XCUUSD | 1 | XCU | 1 | 3000 | 1.06 | 0.21% | 1:500 | 0.20% | -95.47 | 1.57 |
| NGAS | 10000 | USD | 0.1 | 5 | 0.012 | 0.46% | 1:50 | 2.00% | 13.08 | -31.10 |
| US Oil | 1 | USD | 1 | 1000 | 0.019 | 0.03% | 1:50 | 2.00% | -54.99 | -86.71 |
| UK Brent Oil | 1 | USD | 1 | 1000 | 0.021 | 0.03% | 1:50 | 2.00% | -110.50 | -145.60 |
| Cocoa | 100 | USD | 0.01 | 1 | 14.5 | 0.31% | 1:20 | 5.00% | -148.61 | 5.94 |
| CoffeeArab | 100 | USD | 0.01 | 10 | 1.8 | 0.67% | 1:20 | 5.00% | 1.44 | -27.83 |
| CoffeeRobu | 100 | USD | 0.01 | 1 | 7.01 | 0.27% | 1:20 | 5.00% | 16.60 | -324.61 |
| Cotton | 100 | USD | 0.01 | 20 | 0.25 | 0.31% | 1:50 | 2.00% | -2.64 | 0.11 |
| Sugar | 100 | USD | 0.01 | 100 | 0.11 | 0.63% | 1:50 | 2.00% | -1.11 | -1.09 |

`XCUUSD` publishing a contract size of 1 is the same shape of claim that
[venue.md](venue.md) caught NGAS making, so measure it before sizing on it.

## The FX this desk tests

Source: <https://deriv.com/markets/forex/>, 70 rows, of which these. All
1:1000 at 0.10% margin unless noted. Hours H1 = Sun 22:10 - Fri 21:55 GMT.

| instrument | contract | min size | min spread | target % | swap long | swap short |
|---|---:|---:|---:|---:|---:|---:|
| EURUSD | 100000 | 0.01 | 0.00007 | 0.01% | -11.44 | -2.64 |
| GBPUSD | 100000 | 0.01 | 0.00007 | 0.01% | -8.77 | -8.77 |
| USDJPY | 100000 | 0.01 | 0.009 | 0.01% | 5.00 | -20.19 |
| AUDUSD | 100000 | 0.01 | 0.00007 | 0.01% | -1.22 | -4.30 |
| USDCHF | 100000 | 0.01 | 0.00006 | 0.01% | 5.63 | -14.78 |
| USDCAD | 100000 | 0.01 | 0.0001 | 0.01% | 0.83 | -12.74 |
| NZDUSD | 100000 | 0.01 | 0.00011 | 0.03% | -4.36 | -0.18 |
| EURJPY | 100000 | 0.01 | 0.012 | 0.01% | 5.00 | -10.85 |
| GBPJPY | 100000 | 0.01 | 0.013 | 0.01% | 5.00 | -26.27 |
| EURGBP | 100000 | 0.01 | 0.00007 | 0.01% | -7.07 | 0.25 |
| AUDJPY | 100000 | 0.01 | 0.016 | 0.02% | 7.61 | -14.09 |
| CHFJPY | 100000 | 0.01 | 0.028 | 0.03% | -11.06 | 3.57 |

Every one of these has a `...micro` twin at contract 1,000 and min size 0.1,
with the same or a near-identical spread - so **FX micros are nearly free**,
unlike the metals micros. The crosses that are *not* 1:1000: anything quoted
against SGD, HKD, MXN, ZAR is 1:200 at 0.50%.

## Crypto

Source: <https://deriv.com/markets/cryptocurrencies/>, 37 rows. All trade
Sun 00:00 - Sat 24:00 GMT with breaks 21:00-21:10 and 22:06-22:16. Contract
size is 1 for every row; the ticket is set by `min size`.

| instrument | min size | min spread | target % | max leverage | margin % | swap |
|---|---:|---:|---:|---:|---:|---:|
| BTCUSD | 0.01 | 18.424 | 0.04% | 1:800 | 0.13% | -17.59 |
| ETHUSD | 0.1 | 1.58 | 0.11% | 1:800 | 0.13% | -17.28 |
| SOLUSD | 0.5 | 0.14 | 0.23% | 1:400 | 0.25% | -17.37 |
| BNBUSD | 0.1 | 0.731 | 0.16% | 1:400 | 0.25% | -17.82 |
| LTCUSD | 1 | 0.18738 | 0.56% | 1:400 | 0.25% | -18.14 |
| XRPUSD | 100 | 0.0011 | 0.15% | 1:500 | 0.20% | -16.94 |

Swap is negative on **both** sides of every crypto row, so a long/short crypto
basket pays carry twice - the shape
[already recorded for FX](venue.md). Target spreads above 1% appear on
APEUSD 5.72%, FILUSD 7.40%, TRUUSD 8.43% and MLNUSD 14.76%: untradeable on any
intraday clock.

## Synthetics this desk tests

Source: <https://deriv.com/markets/derived-indices/synthetic-indices>, 102 rows,
68 in the families below. All trade Sun 00:00 - Sat 24:00 GMT - no weekend gap,
which is why they are the structure control. Contract size 1 unless noted.

| instrument | min size | min spread | target % | max leverage | margin % | swap |
|---|---:|---:|---:|---:|---:|---:|
| Volatility 75 Index | 0.01 | 15.78 | 0.04% | 1:1000 | 0.10% | -7.50 |
| Volatility 75 (1s) Index | 0.05 | 1.22 | 0.04% | 1:2000 | 0.05% | -7.50 |
| Volatility 25 Index | 0.5 | 0.331 | 0.01% | 1:4000 | 0.03% | -2.50 |
| Volatility 25 (1s) Index | 0.005 | 70.05 | 0.01% | 1:4000 | 0.03% | -2.50 |
| Volatility 100 Index | 1 | 0.27 | 0.05% | 1:1000 | 0.10% | -10.00 |
| Volatility 50 Index | 4 | 0.0264 | 0.03% | 1:2500 | 0.04% | -5.00 |
| Volatility 10 Index | 0.5 | 0.188 | 0.00% | 1:5000 | 0.02% | -1.00 |
| Jump 75 Index | 0.01 | 1.41 | 0.05% | 1:400 | 0.25% | -10.00 |
| Jump 100 Index | 0.1 | 0.05 | 0.21% | 1:250 | 0.40% | -15.00 |
| Jump 25 Index | 0.01 | 10.61 | 0.01% | 1:1200 | 0.08% | -4.00 |
| Step Index (contract 10) | 0.1 | 0.1 | 0.00% | 1:10000 | 0.01% | -1.00 |
| Step Index 1000 | 0.1 | 1 | 0.00% | 1:10000 | 0.01% | -1.00 |
| Range Break 100 Index | 0.01 | 2.6 | 0.01% | 1:125 | 0.80% | -30.00 |
| Range Break 200 Index | 0.01 | 2 | 0.00% | 1:115 | 0.87% | -30.00 |
| Drift Switch Index 30 | 0.1 | 0.43 | 0.07% | 1:2000 | 0.05% | -7.50 |
| Boom 1000 Index | 0.2 | 1.7305 | 0.01% | 1:600 | 0.17% | -36.00 |
| Crash 1000 Index | 0.2 | 0.676 | 0.01% | 1:600 | 0.17% | -18.00 |
| Crash 500 Index | 0.2 | 0.322 | 0.01% | 1:400 | 0.25% | -46.00 |

**`Range Break` and `Drift Switch` are both tradeable**, which matters because
this desk uses them as its level and regime positive controls - a control you
can trade is a control you can be wrong about profitably.

Families present but not tabulated here, because nothing has tested them: DEX
(1500/900/600, UP and DOWN), Snap 50/80, Trek Up/Down, Multi Step 2-4, Skew
Step 4-5, VolSwitch, Ladder Volatility, Exponential Growth 1-2, High Frequency
Vol 10-100, and the AUD/EUR/GBP/USD/Gold Baskets.

## Not published anywhere on the site

Checked and absent, so these still need the live account:

* **Stop-out and margin-call levels.** `margin required %` is a requirement,
  not a stop-out. Nothing on the MT5, help-centre or market pages gives one.
* **Minimum deposit for MT5.** The Standard account card reads "Minimum
  deposit: No". The forex FAQ says 5 USD for forex generally.
* **Per-account-type leverage.** The tables carry one leverage column with no
  Standard / Financial / Financial STP split.
* **A unit for `contract size`.** The metals rows give base currency `XAU` and
  `XAG` and never say "troy ounce" in words.
* **`vol limit`.** The column is undefined on the page. It is *not* known to be
  a maximum volume or a step; do not size against it.

## Redoing this harvest

The tables render ten rows at a time behind a JavaScript pager, so fetching the
HTML gives page 1 only - and a run that quietly returns 10 of 102 rows looks
exactly like a complete one. All the rows are already in the page as Next.js
RSC flight data, so take them from there rather than clicking:

```js
// In a browser on any Deriv market page.
const stream = [...document.querySelectorAll('script')]
  .map(s => s.textContent || '')
  .filter(t => t.includes('__next_f.push'))
  .reduce((acc, t) => {
    const m = t.match(/self\.__next_f\.push\((\[[\s\S]*\])\)\s*;?\s*$/);
    if (!m) return acc;
    try { const a = JSON.parse(m[1]); return typeof a[1] === 'string' ? acc + a[1] : acc; }
    catch { return acc; }
  }, '');
const re = /\{"name":"[^"]+","contract-size":"[^"]*","base-currency":"[^"]*","min-size":"[^"]*","vol-limit":"[^"]*","min-spread":"[^"]*","target-spread-in":"[^"]*","max-effective-leverage":"[^"]*","margin-required":"[^"]*","swap-long-pts":"[^"]*","swap-short-pts":"[^"]*","trading-hours-gmt":"[^"]*"/g;
[...stream.matchAll(re)].map(m => JSON.parse(m[0] + '}'));
```

**Check the row count against the pager's own total** ("Showing 1- 10 of 102")
before trusting the result.
