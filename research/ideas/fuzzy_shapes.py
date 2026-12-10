"""Composite fuzzy labels: which candle shapes move price, and how many are noise.

A human's idea, 2026-12-10, and it is the right one: the interesting patterns
are **combinations** - "bullish, large body, small lower wick" - so collapse
the five `FuzzyCandlesticks` ordinals into one categorical label, bucket the
forward return by it, and surface the labels with enough samples and a
significant t. That is a direct test of a conjunction, which is what an
impulse candle is, and it is strictly better than a linear model over the
ordinals, which can only read a monotone effect in each column separately.

`research/ideas/fuzzy_grid.py` measured the linear version and the tree
version. This measures the shapes themselves.

## The hole in the idea, and it is the whole study

The proposal ends with "filter to `n >= 30` and `abs(t_stat) > 2`, sort by t,
print the top twenty". **That procedure cannot fail to produce results.** The
full label space is 3 x 7 x 5 x 4 x 4 = 1,680 shapes; on a real series a few
hundred of them clear 30 samples; and at a two-sided t of 2 the null expects
about 5% of those to clear by chance. Test 300 buckets and roughly **15
significant shapes appear in a series with nothing in it at all**. Sorted by
t and printed, they read exactly like discoveries.

So this file runs the identical search four ways and reports the counts side
by side:

1. **The real market.** How many shapes clear the bar.
2. **A twin that shuffles whole bars one at a time.** Each bar keeps its own
   open, high, low and close and is only re-scaled, so every bar-shape feature
   reads something exactly as real as the original's - the only kind of twin
   that can control a *bar-shape* feature, since a returns-shuffle with
   synthesised bars has fake shapes and controls nothing here.
   `rehung-bar-shapes-break-bar-derived-nulls` is the same lesson from the
   stop side.

   **The block length must be 1, and getting that wrong is how this file
   first ran.** The levels studies on this desk use 30-bar blocks, to keep
   some volatility clustering alive. For a *forward return over h bars* that
   choice is fatal: two bars h apart sit inside the same block unless they
   straddle a boundary, so at 30-bar blocks about 87% of 4-step pairs survive
   the permutation intact and **the twin reproduces the exact relationship
   under test**. Measured, before the correction: 6 of 9 coarse buckets
   cleared a t of 2 in the 30-bar twin against 7 of 9 in the real market,
   which reads as "the market is barely better than noise" and actually means
   "that control is not a control". A block of 1 destroys every adjacent pair
   while leaving every bar whole, which is the null this question needs. Both
   are printed, the 30-bar arm kept only to show why it cannot be used.
3. **The arithmetic null** - 5% of the buckets tested, stated before the run.
4. **In-sample to out-of-sample carry.** The shapes that clear the bar on the
   first chronological half, re-measured on the second **without
   re-selection**, counting how many hold their sign. This is the proposal's
   own suggestion and it is the one that cannot be gamed: a shape found by
   luck carries at about one half, and a shape that is real carries at close
   to one.

A shape is only interesting if the real count beats both the twin's count and
the arithmetic null, **and** the carry rate beats one half.

## Granularity is a dial, and turning it is the experiment

The finer the label, the more shapes and the fewer samples each - so the
number of false positives rises while the power to find a real one falls.
Three granularities are run so that curve is visible rather than assumed:

| name | fields | label space |
| --- | --- | ---: |
| `coarse` | direction, body | 15 |
| `medium` | direction, body, both wicks | 240 |
| `full` | direction, size, body, both wicks | 1,680 |

If the real market's significant-shape count tracks the twin's at every
granularity, the encoding carries nothing and the `full` table is the one that
would have looked most convincing.

## Cost, which decides whether any of it is a trade

Every bucket's mean forward move is reported in ATR **and** net of the round
trip. `a-shorter-clock-multiplies-cost-in-r`: the same spread costs 0.062 ATR
at 5m, 0.033 at 15m and 0.006 at 4h on this desk's measured median spread, so
a shape that moves price 0.04 ATR is a trade on one clock and not on another.
`fuzzy_grid.py` found the linear signal at 5m to be real, about 0.03 ATR, and
roughly half the round trip - a null by arithmetic rather than by absence.
"""

from __future__ import annotations

import datetime as dt
import sys
import warnings
from pathlib import Path

import numpy as np

warnings.filterwarnings("ignore")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from five_theories import atr, twin  # noqa: E402
from fuzzy_grid import COST_REL, FEEDS, SEED, bars_of, fuzzy_columns  # noqa: E402

#: The fuzzy period the labels are graded against. 30 is the middle of the
#: range the proposal suggests and `fuzzy_grid.py` found the period barely
#: matters: every one from 10 to 100 landed within 0.008 of the same AUC.
PERIOD = 30
THRESHOLDS = (0.5, 1.0, 2.0, 3.0)
#: Which ordinals go into the label, per granularity.
GRAINS = {
    "coarse": ("dir", "body"),
    "medium": ("dir", "body", "upper", "lower"),
    "full": ("dir", "size", "body", "upper", "lower"),
}
#: Bars held. One and four, the horizons `fuzzy_grid.py` swept.
HORIZONS = (1, 4)
#: A bucket needs this many samples before it is looked at - the proposal's
#: own figure.
MIN_N = 30
#: The t a bucket must clear, two-sided, and the share of buckets the null
#: expects to clear it.
T_BAR = 2.0
NULL_SHARE = 0.0455
#: The twin's block length. **1 is the valid null for a forward-return test**;
#: 30 is carried alongside only to show that it is not. See the docstring.
BLOCKS = (1, 30)
#: Where each series is cut for the carry test. The first half selects, the
#: second half judges, and nothing is re-selected on the second.
SPLITS = {"5m": "2023-01-01", "15m": "2023-01-01", "4h": "2013-01-01"}


def labels_of(cols: dict, grain: str) -> np.ndarray:
    """One composite label per bar, as a string, or empty where unwarmed."""
    fields = GRAINS[grain]
    columns = [cols[f"p{PERIOD}_{f}"] for f in fields]
    n = len(columns[0])
    out = np.empty(n, dtype=object)
    for i in range(n):
        values = [c[i] for c in columns]
        if not all(np.isfinite(v) for v in values):
            out[i] = ""
            continue
        out[i] = "_".join(f"{f}{int(v)}" for f, v in zip(fields, values, strict=True))
    return out


def forward(s, unit: np.ndarray, horizon: int) -> tuple[np.ndarray, np.ndarray]:
    """Forward move in ATR from the next bar's open, and the cost in ATR."""
    n = len(s.close)
    fwd = np.full(n, np.nan)
    cost = np.full(n, np.nan)
    for i in range(0, n - horizon - 2):
        if not np.isfinite(unit[i]) or unit[i] <= 0:
            continue
        fwd[i] = (float(s.open[i + 1 + horizon]) - float(s.open[i + 1])) / float(unit[i])
        cost[i] = COST_REL / (float(unit[i]) / float(s.close[i]))
    return fwd, cost


def buckets(
    label: np.ndarray,
    fwd: np.ndarray,
    cost: np.ndarray,
    horizon: int,
    keep: np.ndarray | None = None,
) -> dict[str, tuple[int, float, float, float]]:
    """Per label: n, mean forward R, t, and the net after the round trip.

    Samples are taken every `horizon` bars. At a horizon of `h`, consecutive
    bars share `h - 1` bars of outcome, and `overlapping-outcome-windows-leak`
    records a direction AUC falling from 0.79 to 0.51 once that was removed.
    """
    pots: dict[str, list[tuple[float, float]]] = {}
    for i in range(0, len(label), horizon):
        if not label[i] or not np.isfinite(fwd[i]) or not np.isfinite(cost[i]):
            continue
        if keep is not None and not keep[i]:
            continue
        pots.setdefault(label[i], []).append((fwd[i], cost[i]))
    out = {}
    for name, rows in pots.items():
        if len(rows) < MIN_N:
            continue
        moves = np.array([a for a, _b in rows])
        costs = np.array([b for _a, b in rows])
        mean = float(np.mean(moves))
        se = float(np.std(moves, ddof=1) / np.sqrt(len(moves)))
        t = mean / se if se > 0 else 0.0
        net = abs(mean) - float(np.mean(costs))
        out[name] = (len(rows), mean, t, net)
    return out


def hits(found: dict) -> list[str]:
    return [k for k, (_n, _m, t, _net) in found.items() if abs(t) > T_BAR]


def main() -> None:
    print(
        "\n##### composite fuzzy shapes: how many move price, and how many are noise #####\n"
        f"period {PERIOD}, thresholds {THRESHOLDS}, buckets need n >= {MIN_N} and |t| > {T_BAR}.\n"
        "every search is run on the real market and on a block-shuffled twin whose\n"
        "bars are kept whole, so a bar-shape feature has a control that shares its\n"
        "bar shapes. the arithmetic null is 4.55% of whatever is tested.\n"
    )
    for feed in FEEDS:
        s = bars_of(feed)
        if s is None:
            continue
        cols_r = fuzzy_columns(s, PERIOD, THRESHOLDS, f"p{PERIOD}")
        unit_r = atr(s)
        twins = {}
        for block in BLOCKS:
            t_s = twin(s, block=block, seed=SEED)
            twins[block] = (
                t_s,
                atr(t_s),
                fuzzy_columns(t_s, PERIOD, THRESHOLDS, f"p{PERIOD}"),
            )
        cut = dt.datetime.fromisoformat(SPLITS[feed.label]).replace(tzinfo=dt.UTC)
        stamps = np.array([int(x) / 1e9 for x in s.ts])
        first = stamps < cut.timestamp()
        print(
            f"\n{'=' * 112}\n===== {feed.label}: {len(s.close):,} bars, split {SPLITS[feed.label]} ====="
        )
        for horizon in HORIZONS:
            fwd_r, cost_r = forward(s, unit_r, horizon)
            ahead = {}
            for block, (t_s, unit_t, _c) in twins.items():
                ahead[block] = forward(t_s, unit_t, horizon)
            print(
                f"\n  h={horizon}, cost {float(np.nanmean(cost_r)):.3f} ATR a round trip\n"
                f"  {'grain':8s}{'buckets':>9s}{'real |t|>2':>12s}"
                f"{'twin b=1':>10s}{'twin b=30':>11s}"
                f"{'null':>7s}{'IS hits':>9s}{'carried':>9s}{'of':>5s}{'rate':>7s}"
            )
            for grain in GRAINS:
                lab_r = labels_of(cols_r, grain)
                whole = buckets(lab_r, fwd_r, cost_r, horizon)
                shuf = {}
                for block, (_t, _u, cols_t) in twins.items():
                    fwd_t, cost_t = ahead[block]
                    shuf[block] = buckets(labels_of(cols_t, grain), fwd_t, cost_t, horizon)
                inside = buckets(lab_r, fwd_r, cost_r, horizon, keep=first)
                outside = buckets(lab_r, fwd_r, cost_r, horizon, keep=~first)
                picked = hits(inside)
                carried = 0
                judged = 0
                for name in picked:
                    if name not in outside:
                        continue
                    judged += 1
                    if np.sign(outside[name][1]) == np.sign(inside[name][1]):
                        carried += 1
                rate = f"{carried / judged:.2f}" if judged else "-"
                print(
                    f"  {grain:8s}{len(whole):>9d}{len(hits(whole)):>12d}"
                    f"{len(hits(shuf[1])):>10d}{len(hits(shuf[30])):>11d}"
                    f"{NULL_SHARE * len(whole):>7.1f}{len(picked):>9d}{carried:>9d}"
                    f"{judged:>5d}{rate:>7s}"
                )
            # The shapes themselves, at the granularity the proposal suggests.
            lab_r = labels_of(cols_r, "medium")
            whole = buckets(lab_r, fwd_r, cost_r, horizon)
            inside = buckets(lab_r, fwd_r, cost_r, horizon, keep=first)
            outside = buckets(lab_r, fwd_r, cost_r, horizon, keep=~first)
            ranked = sorted(whole.items(), key=lambda kv: -abs(kv[1][2]))[:8]
            if ranked:
                print(
                    f"\n    the eight strongest `medium` shapes, whole sample, with the\n"
                    f"    halves beside them and the cost already taken off `net`\n"
                    f"    {'shape':28s}{'n':>7s}{'R':>8s}{'t':>7s}{'net':>8s}"
                    f"{'IS R':>8s}{'IS t':>7s}{'OOS R':>8s}{'OOS t':>7s}"
                )
                for name, (n, mean, t, net) in ranked:
                    i_m, i_t = (
                        (inside[name][1], inside[name][2]) if name in inside else (np.nan, np.nan)
                    )
                    o_m, o_t = (
                        (outside[name][1], outside[name][2])
                        if name in outside
                        else (np.nan, np.nan)
                    )
                    print(
                        f"    {name:28s}{n:>7d}{mean:>+8.3f}{t:>7.1f}{net:>+8.3f}"
                        f"{i_m:>+8.3f}{i_t:>7.1f}{o_m:>+8.3f}{o_t:>7.1f}"
                    )


if __name__ == "__main__":
    main()
