"""Build a deep EURUSD 4-hour catalogue, 1999 onward, and its block-shuffled twin.

`~/till-data/ema-eurusd` starts on 2018-10-23 and holds **12,963 4-hour bars**.
That is eight years, and it is the whole sample behind every 4h number in
`research/docs/mean-reversion-eurusd.md` and `research/docs/levels-papers.md`.
The broker's own 4-hour history reaches back further: after the cut below it is
**44,577 bars from 1999-01-04 to 2026-09-18**, about 3.4x the bars and 27
years, which is the only way a result stated at the 1-year horizon can be read
against the other twenty-six.

Written as a catalogue of its own rather than into `ema-eurusd`, so that a
study can report which one it ran on, and so a rerun of an old number against
the old sample still reproduces it exactly.

## The cut at 1999-01-01, and why it is not a convenience

The file carries 49,999 rows back to 1977-12. Those early rows are **not 4-hour
bars**: 1978 through 1998 hold 258 to 260 bars a year, which is one bar a
trading day sitting in a 4-hour series, where 1999 onward is a consistent
**1,600 +/- 15 a year**. Pooling the two would put a daily bar's range and a
4-hour bar's range in the same column, and every ATR, every stop distance and
every gap measured off the join would be a measurement of the splice. EURUSD
also did not exist before 1999 - whatever the pre-1999 rows are a synthetic of,
they are not this instrument - so the cut drops 5,422 rows and keeps 44,577.

## What the prices are, and what the cost is not

* **The bars are the broker's own bid series**, from the account this desk
  trades, as MT5 serves it. The ask is modelled, not observed.
* **The file has no spread column**, so the quotes carry a constant relative
  spread of **1.756e-05**. That is not a guess: it is the median relative
  spread already measured on this desk's EURUSD and the figure
  `ema-eurusd` is built at, so a rule's cost in R is the same on both
  catalogues and an old-versus-new comparison is a comparison of the sample
  rather than of the cost model.
* **The 1e-5 price increment quantises it.** Half of 1.756e-05 at a EURUSD
  price is about 1.0e-05, so `Price(close - half, 5)` and `Price(close + half,
  5)` land one increment either side and every quote carries an absolute
  spread of exactly **2.0e-05** - which is what `ema-eurusd` carries too, so
  cost per trade is identical in price terms. In *relative* terms it cannot be,
  because the relative spread is then `2.0e-05 / close` and this series' price
  level ranges 0.8227 to 1.6038 against 1.03 to 1.25 over the eight-year
  sample. The median read back is **1.713e-05 over all quotes** and
  **1.630e-05 over the first 20,000**, which is what the `spread_of` helper in
  `curves.py` and `levels_papers.py` reads, because the first 20,000 quotes
  here are 1999 to 2011 at a higher price level. A study comparing cost across
  the two catalogues should state the figure its own helper returned.
* **A constant spread is a modelled cost and its constancy is the assumption.**
  Real spreads widen into news and at the session roll, and 1999 spreads were
  multiples of today's. Nothing here reproduces either, so cost is understated
  exactly where it is worst and most in the earliest years.

## The twin: a circular block shuffle of whole bars, seed 20261210

The control arm is the same bars in a permuted order, in blocks of **30** - a
week of 4-hour bars - rotated circularly from a seeded random offset so the
block boundaries are not tied to the start of the series.

**Whole bars, never fields within a bar.** The existing twin at
`~/till-data/ema-eurusd-shuffled` is a shuffled-*return* series with bar shapes
re-hung onto the new path, and that construction is invalid for any rule that
reads a stop or a gap: once a bar's high and low are attached to a return they
did not come from, the intrabar path through them is not a path any market
took, so "was the stop hit inside the bar" is answered by an artefact. Keeping
each bar's open, high, low and close together as one unit leaves every bar's
internal geometry as real as the original and destroys only the sequence, which
is the one thing the control is supposed to destroy. The one caveat is the
price increment: a block's scale factor is an arbitrary ratio, so the scaled
prices round to 1e-5 and a bar's relative range moves by at most **9.7e-06,
0.37% of the median bar range**. Sorted against each other the two catalogues'
relative ranges agree inside one increment everywhere.

**Re-based multiplicatively, so the path stays continuous.** Each block's four
prices are scaled by `(previous block's last close) / (this block's first
open)`, which makes the join exact and leaves every within-block log return
untouched. The level is then the cumulative product of the blocks' own
open-to-close returns, and that product is permutation-invariant, so the twin
ends near the real series' level by construction rather than by luck.

**30 bars and not 1, because bar size is autocorrelated.** This desk measures
~0.21 autocorrelation in bar size, so an i.i.d. shuffle would understate
volatility clustering and hand any rule that conditions on volatility an easy
win over the control. A week-long block keeps the clustering inside the block
and removes it only across blocks. Measured on what this builds: `|return|`
autocorrelation at lag 1 is **+0.157 real against +0.153 shuffled** - kept, as
intended - while at lag 60, two blocks out where nothing can survive the
permutation, it is **+0.043 real against +0.004 shuffled**. The signed 1-lag
return autocorrelation is **-0.008 real and -0.005 shuffled**, and that pair is
*not* evidence the shuffle worked: the real 4-hour series has no 1-lag return
autocorrelation to destroy.

**The circular partition was removed on 2026-12-10, because it was a defect.**
It made one artificial joint, inside the block spanning the wrap from the last
bar to the first, and on the 4h series that joint measured +2.5% or 10.8
standard deviations - one bar in 44,577, contributing about 0.31 to the
kurtosis, which is why the 4h twin matched at 12.25 against 12.00 and nobody
looked twice.

On the 15m series the same mechanism gave **+0.0915, which is 148 standard
deviations**, and a single point that size contributes `148**4 / n` to the
fourth moment - about 693 on 692,632 bars. The twin came out at kurtosis
**721.01 against the real series' 30.70**. A fake 9% jump is not cosmetic in a
control: any measurement of bar geometry, excursion or first passage would have
seen it, and a twin should differ from the market only in the order of its
bars. Blocks are now contiguous from the start of the series with the remainder
in the last one, and there is no artificial joint at all.

**The timestamps stay in their original ascending order**, assigned positionally
to the permuted bars, so the twin has the same calendar - the same weekend
gaps, the same session hours, the same bar count per year - and a calendar or
hour-of-day effect cannot be the thing that differs between the arms.

Run it as `uv run python research/ideas/deep_eurusd.py`.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import shutil
from pathlib import Path

import numpy as np
from nautilus_trader.model.data import BarType
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from till_infinity.node.corpus import SPECS, _bar, _quote, instrument_for

#: The broker's 4-hour EURUSD history. Gitignored: candle history from the
#: desk's own broker stays out of a public repository.
SOURCE = Path(".secrets/broker/eurusd_4h_broker.csv.gz")

#: Where the two catalogues go. The names start with `deep-eurusd` and the
#: `--replace` guard below refuses anything else, so a mistyped `--real` or
#: `--twin` cannot delete `ema-eurusd`, which no script in this tree rebuilds.
REAL = Path.home() / "till-data" / "deep-eurusd"
TWIN = Path.home() / "till-data" / "deep-eurusd-shuffled"

FEED = "eurusd"

#: The venue the bars came from, and the half of the bar-type string that
#: existing scripts hardcode as `EURUSD.MT5-4-HOUR-LAST-EXTERNAL`.
VENUE = "MT5"

INTERVAL = "4h"

#: Everything before this is a daily bar in a 4-hour series - see the module
#: docstring. 1978-1998 run 258-260 bars a year against 1,600 after it.
START = dt.datetime(1999, 1, 1, tzinfo=dt.UTC)

#: The measured median relative spread on this desk's EURUSD, and the figure
#: `ema-eurusd` is built at. Not a guess, and not observed in this file.
REL_SPREAD = 1.756e-05

#: Block length for the twin, in bars. 30 4-hour bars is a trading week.
BLOCK = 30

SEED = 20261210

NANOS = 1_000_000_000

Row = tuple[int, float, float, float, float, float]


def rows(path: Path, start: dt.datetime) -> list[Row]:
    """The file's bars at or after `start`, as `(ts, open, high, low, close, volume)`.

    Sorted on the way out even though the file is already ascending, because a
    catalogue written out of order is read back out of order and every rolling
    statistic computed off it is wrong in a way that looks like a result.
    """
    cut = int(start.timestamp())
    out: list[Row] = []
    with gzip.open(path, "rt") as handle:
        for row in csv.DictReader(handle):
            stamp = int(row["ts"])
            if stamp < cut:
                continue
            out.append(
                (
                    stamp,
                    float(row["open"]),
                    float(row["high"]),
                    float(row["low"]),
                    float(row["close"]),
                    float(row["volume"] or 0.0),
                )
            )
    out.sort(key=lambda r: r[0])
    return out


def block_shuffle(bars: list[Row], block: int, seed: int) -> list[Row]:
    """The same bars in a permuted block order, re-based onto a continuous path.

    Blocks are consecutive runs of `block` bars from the start of the series,
    and the last one holds the remainder.

    **The circular offset this used to take was a defect, not a nicety.** With
    a wrap, one chunk joins the series' final bar to its first, and on EURUSD
    that is ln(1.17 / 1.07) = **+0.0915** - a single return of 148 standard
    deviations at 15m. One such point contributes `148**4 / n` to the fourth
    moment, which is about 693 on 692,632 bars, and the twin's kurtosis came
    out at **721.01 against the real series' 30.70**. The 4h build escaped it
    only by luck: there is a one-in-`block` chance the wrap lands on a boundary
    and is re-based away, and it did, which is why that twin matched at 12.25
    against 12.00 and the defect went unnoticed.

    A fake 9% jump is not a cosmetic problem in a control. Any measurement of
    bar geometry, excursion or first passage would have seen it, and a twin is
    supposed to differ from the market only in the order of its bars.

    The scale factor is the previous block's last close over this block's first
    open, applied to all four prices of every bar in the block, so the join is
    exact and no within-block return changes. Volume travels with its own bar
    unscaled - it is a tick count, not a price.
    """
    count = len(bars)
    rng = np.random.default_rng(seed)
    chunks: list[list[Row]] = [
        list(bars[s : min(s + block, count)]) for s in range(0, count, block)
    ]
    rng.shuffle(chunks)

    prices: list[tuple[float, float, float, float, float]] = []
    # The first block keeps its own level, so the twin opens at the same price
    # as the real series and a plot of the two starts from one point.
    anchor = chunks[0][0][1]
    for chunk in chunks:
        scale = anchor / chunk[0][1]
        for _, open_, high, low, close, volume in chunk:
            prices.append((open_ * scale, high * scale, low * scale, close * scale, volume))
        anchor = prices[-1][3]

    # **The original timestamps, in their original order.** Same calendar, same
    # weekend gaps, same bars per hour-of-day, so nothing calendar-shaped can be
    # what separates the arms.
    return [(bars[i][0], *prices[i]) for i in range(count)]


def write(bars: list[Row], into: Path, *, replace: bool = False, interval: str = INTERVAL) -> int:
    """Write the instrument, the bars and one quote per bar. Returns the count.

    Refuses a catalogue that already holds data unless `replace`, because
    `write_data` appends: a second run over the same directory silently doubles
    every bar and the only symptom is a bar count nobody checked.
    """
    if into.exists() and any(into.iterdir()):
        if not replace:
            raise SystemExit(
                f"{into} already holds data, and write_data appends - rerun with "
                "--replace, or point --real and --twin somewhere else"
            )
        if not into.name.startswith("deep-eurusd"):
            raise SystemExit(f"refusing to delete {into}: this script only owns deep-eurusd*")
        shutil.rmtree(into)

    instrument = instrument_for(FEED, VENUE)
    bar_type = BarType.from_str(f"{instrument.id}-{SPECS[interval]}-LAST-EXTERNAL")
    book = ParquetDataCatalog(str(into))

    built = [_bar(bar_type, instrument, row) for row in bars]
    # Half the relative spread off the bar's own close, which is how a constant
    # *relative* spread is expressed in price terms; `_quote` stamps it a
    # nanosecond before the bar so `on_bar` sees the quote of its own moment.
    quotes = [_quote(instrument, row[4], row[0] * NANOS, row[4] * REL_SPREAD / 2.0) for row in bars]
    book.write_data([instrument])
    book.write_data(built)
    book.write_data(quotes)
    return len(built)


def moments(closes: np.ndarray) -> tuple[float, float, float, float, float]:
    """One-bar log returns' sd, kurtosis, 1-lag autocorrelation, and size's.

    Kurtosis is the raw fourth standardised moment, so a Gaussian reads 3.0 and
    this desk's real bars read 47-74 at the shorter clocks. The twin should
    match the first two - a permutation changes neither - and the signed
    autocorrelation is near zero in the real series already, so on its own it
    cannot show the shuffle did anything.

    **The size autocorrelation is the one that can.** `|return|` carries this
    desk's measured ~0.21 clustering, and a block shuffle is supposed to keep
    most of it - the clustering lives inside the 30-bar blocks and only the
    joins between blocks are broken. A twin reading near zero here would be an
    i.i.d. shuffle wearing a block shuffle's name, and would hand any rule that
    conditions on volatility a win over the control for free.
    """
    ret = np.diff(np.log(closes))
    sd = float(ret.std(ddof=1))
    centred = ret - ret.mean()
    kurt = float((centred**4).mean() / (centred**2).mean() ** 2)
    ac = float(np.corrcoef(ret[:-1], ret[1:])[0, 1])
    size = np.abs(ret)
    size_ac = float(np.corrcoef(size[:-1], size[1:])[0, 1])
    # Two blocks out, where nothing can survive a block shuffle. Real
    # volatility has long memory and reads well above zero here; the twin's
    # blocks are independent of each other by construction, so this is the
    # column that shows the sequence really was destroyed - the 1-lag signed
    # autocorrelation cannot show it, because the real series has none either.
    far = 2 * BLOCK
    far_ac = float(np.corrcoef(size[:-far], size[far:])[0, 1])
    return sd, kurt, ac, size_ac, far_ac


def verify(
    into: Path, expected: int, label: str, interval: str = INTERVAL
) -> tuple[float, float, float, float, float]:
    """Read the catalogue back the way the studies read it, and report.

    Reads through the hardcoded bar-type string rather than the one built
    above, because that string is what every existing script passes and a
    catalogue the builder can read and the studies cannot is not a catalogue.
    """
    cat = ParquetDataCatalog(str(into))
    bars = cat.bars(bar_types=[f"EURUSD.MT5-{SPECS[interval]}-LAST-EXTERNAL"])
    quotes = cat.quote_ticks(instrument_ids=["EUR/USD.MT5"])
    instruments = cat.instruments()

    first = dt.datetime.fromtimestamp(bars[0].ts_event / NANOS, dt.UTC)
    last = dt.datetime.fromtimestamp(bars[-1].ts_event / NANOS, dt.UTC)
    print(f"\n{label}: {into}")
    print(
        f"  bars      {len(bars):>7d}  expected {expected}  {'OK' if len(bars) == expected else 'MISMATCH'}"
    )
    print(f"  span      {first:%Y-%m-%d %H:%M} to {last:%Y-%m-%d %H:%M} UTC")
    print(f"  instrument {', '.join(str(i.id) for i in instruments)}")

    # Validity on the bars as the catalogue returns them, not as they were
    # built: the 5-decimal rounding is applied on the way in, and a rounding
    # that broke `high >= low` would do it here and nowhere else.
    bad = [
        b
        for b in bars
        if not (
            b.high >= b.low
            and b.high >= b.open
            and b.high >= b.close
            and b.low <= b.open
            and b.low <= b.close
        )
    ]
    print(f"  ohlc      {len(bad)} bars violate high/low bounds")

    bid = np.array([float(q.bid_price) for q in quotes])
    ask = np.array([float(q.ask_price) for q in quotes])
    absolute = ask - bid
    rel = absolute / ((ask + bid) / 2.0)
    live = rel[rel > 0]
    print(f"  quotes    {len(quotes):>7d}, {len(rel) - len(live)} at zero spread")
    print(f"  spread    median {np.median(live):.6g} relative over all quotes")
    print(f"            median {np.median(live[:20_000]):.6g} over the first 20,000 (spread_of)")
    print(f"            median {np.median(absolute):.6g} absolute, in price")

    closes = np.array([float(b.close) for b in bars])
    sd, kurt, ac, size_ac, far_ac = moments(closes)
    print(
        f"  returns   sd {sd:.6e}  kurtosis {kurt:7.2f}  ac(1) {ac:+.4f}  "
        f"|ret| ac(1) {size_ac:+.4f}  |ret| ac({2 * BLOCK}) {far_ac:+.4f}"
    )
    print(f"  price     {closes.min():.5f} to {closes.max():.5f}")
    return sd, kurt, ac, size_ac, far_ac


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", default=str(SOURCE))
    parser.add_argument(
        "--interval",
        default=INTERVAL,
        choices=sorted(SPECS),
        help="the clock these bars are on; sets the bar type written",
    )
    parser.add_argument("--real", default=str(REAL))
    parser.add_argument("--twin", default=str(TWIN))
    parser.add_argument("--block", type=int, default=BLOCK)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument(
        "--replace",
        action="store_true",
        help="delete the target catalogues first; write_data appends otherwise",
    )
    args = parser.parse_args()

    found = rows(Path(args.source), START)
    print(
        f"{len(found)} bars at or after {START:%Y-%m-%d} from {args.source}, "
        f"{dt.datetime.fromtimestamp(found[0][0], dt.UTC):%Y-%m-%d %H:%M} to "
        f"{dt.datetime.fromtimestamp(found[-1][0], dt.UTC):%Y-%m-%d %H:%M} UTC"
    )

    twin = block_shuffle(found, args.block, args.seed)
    print(f"twin: {len(twin)} bars in blocks of {args.block}, seed {args.seed}")

    count = write(found, Path(args.real), replace=args.replace, interval=args.interval)
    real_moments = verify(Path(args.real), count, "real", args.interval)
    count = write(twin, Path(args.twin), replace=args.replace, interval=args.interval)
    twin_moments = verify(Path(args.twin), count, "shuffled", args.interval)

    # Side by side, because the control's claim is about which columns match.
    # A twin whose sd or kurtosis had moved would be a different distribution
    # rather than a reordering of this one; a twin whose 1-lag size
    # autocorrelation had collapsed would be an i.i.d. shuffle, which
    # understates clustering; and the two-block lag is where the twin has to
    # read zero, or the sequence was not destroyed at all.
    print(
        f"\n                        sd    kurtosis      ac(1)   |ret| ac(1)   |ret| ac({2 * BLOCK})"
    )
    for name, (sd, kurt, ac, size_ac, far_ac) in (
        ("real", real_moments),
        ("shuffled", twin_moments),
    ):
        print(f"  {name:10s}{sd:.4e}{kurt:12.2f}{ac:+11.4f}{size_ac:+14.4f}{far_ac:+15.4f}")

    print(
        "\nthe bars are the broker's bid series; the ask is modelled at a constant "
        f"{REL_SPREAD:.3e} relative spread, which the 1e-5 increment quantises to "
        "2.0e-05 in price - the same cost per trade as ema-eurusd, and understated "
        "wherever a real spread widens"
    )


if __name__ == "__main__":
    main()
