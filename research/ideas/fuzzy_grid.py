"""Nautilus `FuzzyCandlesticks` as a short-horizon feature, swept and controlled.

The question is a human's, asked 2026-12-10: what parameters does
`FuzzyCandlesticks` want for scalping and short-term trading, do multi-period
combinations help, and does it compose with `AverageTrueRange`,
`VolatilityRatio`, `KeltnerPosition`, `DonchianChannel` and `Swings`.

The paste that came with it is right about the thing that matters most, and it
is worth repeating before any number: **this is a descriptive feature
extractor, not a signal generator.** There is no "best" parameter set in the
abstract; there is only whether a given encoding carries information about a
payoff. So this file does not look for the parameters that produce the most
`BODY_TREND` labels. It asks, for each cell of a pre-registered grid, whether
the labels predict the sign of the next few bars' move **out of sample, after
cost, and better than a market with no order in it.**

## What `FuzzyCandlesticks` actually returns, measured

`FuzzyCandlesticks(period, threshold1=0.5, threshold2=1.0, threshold3=2.0,
threshold4=3.0)`, fed `update_raw(open, high, low, close)`, exposes `.value`
and `.vector` as five ordinals:

| field | members |
| --- | --- |
| `CandleDirection` | BULL, BEAR, NONE |
| `CandleSize` | NONE, VERY_SMALL, SMALL, MEDIUM, LARGE, VERY_LARGE, EXTREMELY_LARGE |
| `CandleBodySize` | NONE, SMALL, MEDIUM, LARGE, **TREND** |
| upper / lower `CandleWickSize` | NONE, SMALL, MEDIUM, LARGE |

The thresholds are standard-deviation multiples against the rolling `period`
window, so the grading is **scale-free without a scale**: `BODY_TREND` means
the same on gold at 4,000 as on EURUSD at 1.09, and none of this needs a
`unit` or a `check_scale` call. `a-synthetic-at-price-one-hides-scale-bugs` is
the note on what happens when a fixed-fraction encoding gets that wrong.
`till_infinity/indicators/fuzzy.py` already wraps it and makes the same
argument at more length.

## The one number that decides whether scalping is on the table

Before any parameter: the spread. `a-shorter-clock-multiplies-cost-in-r`
records the same spread costing 19 times more in R at 15m than at 1d. This
file prints, per clock, the round-trip cost as a fraction of the median ATR
before it fits anything, because a feature that moves the next bar by 0.05 ATR
is worthless on a clock where the round trip costs 0.10.

## The grid, pre-registered

Periods from the paste's own range, 10 to 100, and its three threshold sets:

* `default` (0.5, 1.0, 2.0, 3.0) - as shipped
* `sensitive` (0.3, 0.8, 1.5, 2.5) - the paste's suggestion when everything
  grades MEDIUM
* `strict` (1.0, 1.5, 2.5, 3.5) - its suggestion when everything grades LARGE

Plus three cells the paste's framing implies but does not name:

* `stack` - periods 10, 30 and 100 at once, fifteen ordinals, which is the
  multi-period combination asked about
* `composed` - no fuzzy features at all: the ATR-relative body, the
  `VolatilityRatio`, the `KeltnerPosition`, where price sits in the
  `DonchianChannel`, and `Swings` direction, age and length
* `both` - `stack` and `composed` together

`composed` is the control that matters for the composition question. If
`both` does not beat `composed`, the fuzzy grading is adding nothing to five
indicators that were already there.

## The protocol, and the twin that is correct for a bar-shape feature

Predict-then-learn in time order with `river`, the protocol
`research/harness/bjorgum_model.py` and `research/ideas/touch_model.py` both
use, so every score is produced before the model has seen its own label.

Samples are taken every `h` bars, not every bar. That is not thrift: at a
horizon of `h` bars, consecutive rows share `h - 1` bars of outcome, and
`overlapping-outcome-windows-leak` records a direction AUC collapsing from
0.79 to 0.51 when that overlap was removed.

**The twin is a block shuffle of whole bars, not a returns shuffle, and for
this study the difference is the whole argument.** Every feature here is a
*bar shape*. A twin built by re-hanging synthesised bars onto a shuffled
return path has fake bar shapes, so it cannot say whether a bar-shape feature
is real - it can only say whether the return order is.
`rehung-bar-shapes-break-bar-derived-nulls` is the same lesson from the stop
side. So the twin keeps each bar's open, high, low and close together, permutes
the order in 30-bar blocks and re-bases multiplicatively, which leaves every
bar's internal geometry exactly as real as the original's and destroys only the
sequence. `how-markets-differ-from-every-simple-process` is why this cannot be
skipped: real bars are measurably **wickier** than any simple process, so a
wick-based feature fires more on real data for mechanical reasons and inherits
that as a fake edge.

## The prior, stated before the result

`direction-is-closed-not-just-null` records direction work on this desk
finding a planted drift and then earning 2% of a spread. The expected outcome
here is therefore a null, and the reason to run it anyway is that these are a
specific encoding nobody has measured on this desk, and the composition
question has a clean answer either way.

And `fit-on-the-edge-not-the-score`: the AUC table is diagnostic, the edge
table is the result. `touch_model.py` has just produced the sharpest instance
on record - AUC 0.87 on one label and 0.50 on the payoff, from the same
features on the same events - so an AUC here means nothing until the quintile
P&L sits beside it.
"""

from __future__ import annotations

import datetime as dt
import os
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path

import numpy as np

warnings.filterwarnings("ignore")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from five_theories import Series, atr, twin  # noqa: E402
from nautilus_trader.indicators.fuzzy_candlesticks import FuzzyCandlesticks  # noqa: E402
from nautilus_trader.indicators.trend import Swings  # noqa: E402
from nautilus_trader.indicators.volatility import (  # noqa: E402
    AverageTrueRange,
    DonchianChannel,
    KeltnerPosition,
    VolatilityRatio,
)
from nautilus_trader.persistence.catalog import ParquetDataCatalog  # noqa: E402
from river import (  # noqa: E402
    compose,
    ensemble,
    forest,
    linear_model,
    naive_bayes,
    preprocessing,
    tree,
)

CATALOGUE = os.environ.get("TILL_CATALOGUE", "/home/ose/till-data/ema-eurusd")
DEEP = "/home/ose/till-data/deep-eurusd"
#: The measured median relative EURUSD spread on this desk. Pinned rather than
#: read off a catalogue, because at five decimals the spread quantises to
#: 2e-05 absolute and the relative figure then depends on the price level the
#: series happens to span.
COST_REL = 1.756e-05
#: The paste's threshold sets, by the names it gives them.
THRESHOLDS = {
    "default": (0.5, 1.0, 2.0, 3.0),
    "sensitive": (0.3, 0.8, 1.5, 2.5),
    "strict": (1.0, 1.5, 2.5, 3.5),
}
PERIODS = (10, 20, 30, 50, 100)
#: The multi-period combination, at the shipped thresholds.
STACK = (10, 30, 100)
#: Bars held. One is the next bar, four and twelve are the short-term
#: horizons; the grid is swept at four and the winner re-run at all three.
HORIZONS = (1, 4, 12)
GRID_H = 4
BURN = 200
BUCKETS = 5
BLOCK = 30
SEED = 20261210


@dataclass(frozen=True, slots=True)
class Feed:
    label: str
    spec: str
    catalogue: str


FEEDS = (
    Feed("5m", "5-MINUTE-LAST-EXTERNAL", CATALOGUE),
    Feed("15m", "15-MINUTE-LAST-EXTERNAL", CATALOGUE),
    Feed("4h", "4-HOUR-LAST-EXTERNAL", DEEP),
)


def bars_of(feed: Feed) -> Series | None:
    cat = ParquetDataCatalog(feed.catalogue)
    bars = cat.bars(bar_types=[f"EURUSD.MT5-{feed.spec}"])
    if not bars:
        return None
    return Series(
        ts=np.array([b.ts_event for b in bars], dtype=np.int64),
        open=np.array([float(b.open) for b in bars]),
        high=np.array([float(b.high) for b in bars]),
        low=np.array([float(b.low) for b in bars]),
        close=np.array([float(b.close) for b in bars]),
    )


def fuzzy_columns(s: Series, period: int, thresholds: tuple, tag: str) -> dict[str, np.ndarray]:
    """The five ordinals per bar, as float columns a linear model can read.

    An ordinal is handed over as a number because that is what it is - the
    categories are ranked - and the alternative, one-hot, would multiply the
    column count by five for an encoding whose whole point is that it is
    ordered.
    """
    ind = FuzzyCandlesticks(period, *thresholds)
    n = len(s.close)
    cols = {
        f"{tag}_dir": np.full(n, np.nan),
        f"{tag}_size": np.full(n, np.nan),
        f"{tag}_body": np.full(n, np.nan),
        f"{tag}_upper": np.full(n, np.nan),
        f"{tag}_lower": np.full(n, np.nan),
    }
    for i in range(n):
        ind.update_raw(float(s.open[i]), float(s.high[i]), float(s.low[i]), float(s.close[i]))
        if not ind.initialized:
            continue
        # `.value` is a `FuzzyCandle` object, not a tuple - its repr prints
        # like one, which is a good way to lose an afternoon. `.vector` is the
        # iterable: five enum members in the documented order.
        for key, value in zip(cols, ind.vector, strict=True):
            cols[key][i] = float(int(value))
    return cols


def composed_columns(s: Series) -> dict[str, np.ndarray]:
    """The five indicators the question asks about composing with."""
    n = len(s.close)
    atr_i = AverageTrueRange(14)
    vol_i = VolatilityRatio(10, 50)
    don_i = DonchianChannel(20)
    kel_i = KeltnerPosition(20, 2.0)
    swing_i = Swings(10)
    cols = {
        "body_atr": np.full(n, np.nan),
        "range_atr": np.full(n, np.nan),
        "vol_ratio": np.full(n, np.nan),
        "keltner": np.full(n, np.nan),
        "donchian_pos": np.full(n, np.nan),
        "swing_dir": np.full(n, np.nan),
        "swing_age": np.full(n, np.nan),
        "swing_len": np.full(n, np.nan),
    }
    for i in range(n):
        h, low_, c, o = (
            float(s.high[i]),
            float(s.low[i]),
            float(s.close[i]),
            float(s.open[i]),
        )
        atr_i.update_raw(h, low_, c)
        vol_i.update_raw(h, low_, c)
        don_i.update_raw(h, low_)
        kel_i.update_raw(h, low_, c)
        swing_i.update_raw(h, low_, dt.datetime.fromtimestamp(int(s.ts[i]) / 1e9, dt.UTC))
        unit = atr_i.value if atr_i.initialized else 0.0
        if unit > 0:
            cols["body_atr"][i] = (c - o) / unit
            cols["range_atr"][i] = (h - low_) / unit
        if vol_i.initialized:
            cols["vol_ratio"][i] = vol_i.value
        if kel_i.initialized:
            cols["keltner"][i] = kel_i.value
        if don_i.initialized:
            width = don_i.upper - don_i.lower
            if width > 0:
                cols["donchian_pos"][i] = (c - don_i.lower) / width
        if swing_i.initialized:
            cols["swing_dir"][i] = float(swing_i.direction)
            cols["swing_age"][i] = float(min(swing_i.duration, 200))
            cols["swing_len"][i] = float(swing_i.length) / unit if unit > 0 else np.nan
    return cols


def cells() -> dict[str, list[tuple[int, tuple]]]:
    """The pre-registered grid. A cell is a list of (period, thresholds)."""
    out: dict[str, list[tuple[int, tuple]]] = {}
    for name, thr in THRESHOLDS.items():
        for period in PERIODS:
            out[f"fuzzy p{period} {name}"] = [(period, thr)]
    out["stack 10+30+100"] = [(p, THRESHOLDS["default"]) for p in STACK]
    out["composed"] = []
    out["both"] = [(p, THRESHOLDS["default"]) for p in STACK]
    return out


def features_for(s: Series, cell: list[tuple[int, tuple]], composed: bool) -> dict:
    cols: dict[str, np.ndarray] = {}
    for period, thr in cell:
        cols.update(fuzzy_columns(s, period, thr, f"p{period}"))
    if composed:
        cols.update(composed_columns(s))
    return cols


def samples(
    cols: dict,
    s: Series,
    unit: np.ndarray,
    horizon: int,
    cost_rel: float,
) -> list[tuple[int, dict, bool, float, float]]:
    """One row every `horizon` bars: features, label, forward R and cost in R.

    The stride is the whole point. Consecutive bars share `horizon - 1` bars
    of outcome, and a model fitted on all of them reports a t computed on a
    sample it does not have.
    """
    n = len(s.close)
    keys = list(cols)
    out = []
    for i in range(0, n - horizon - 2, horizon):
        if not np.isfinite(unit[i]) or unit[i] <= 0:
            continue
        values = [cols[k][i] for k in keys]
        if not all(np.isfinite(v) for v in values):
            continue
        entry = float(s.open[i + 1])
        leave = float(s.open[i + 1 + horizon])
        fwd = (leave - entry) / float(unit[i])
        cost_r = cost_rel / (float(unit[i]) / float(s.close[i]))
        out.append((i, dict(zip(keys, values, strict=True)), fwd > 0.0, fwd, cost_r))
    return out


#: The model families, all of them online so the predict-then-learn protocol
#: is identical across them.
#:
#: **This is not a model beauty contest, it is a test of the encoding.** The
#: fuzzy outputs are ordinal categories, and a linear model on ordinals can
#: only read a *monotone* effect - "more body is more bullish". An impulse
#: candle is not monotone in any single column; it is a **conjunction**, body
#: TREND *and* size EXTREMELY_LARGE *and* both wicks SMALL. A logistic
#: regression cannot represent that and a tree can, so a linear null is not
#: evidence the encoding is empty. These families close exactly that hole.
#:
#: Measured throughput on this box, which is why the slow two are run on the
#: middle clock rather than everywhere: logistic 5,200 rows a second,
#: Hoeffding tree 1,550, Gaussian naive Bayes 980, AdaBoost 280, adaptive
#: random forest 108.
MODELS = {
    "logistic": lambda: compose.Pipeline(
        preprocessing.StandardScaler(), linear_model.LogisticRegression()
    ),
    "hoeffding tree": lambda: tree.HoeffdingTreeClassifier(grace_period=200),
    "gaussian nb": lambda: naive_bayes.GaussianNB(),
    "adaboost trees": lambda: ensemble.AdaBoostClassifier(
        model=tree.HoeffdingTreeClassifier(grace_period=200), n_models=5, seed=SEED
    ),
    "random forest": lambda: forest.ARFClassifier(n_models=10, seed=SEED),
}
#: The families fast enough to run on 5m, where the sample is largest.
FAST = ("logistic", "hoeffding tree", "gaussian nb")


def online(rows: list, family: str = "logistic") -> list[tuple[float, bool, float, float]]:
    """Predict-then-learn in time order. Returns (score, label, fwd, cost)."""
    model = MODELS[family]()
    out = []
    for k, (_i, x, y, fwd, cost) in enumerate(rows):
        if k > BURN:
            out.append((model.predict_proba_one(x).get(True, 0.5), y, fwd, cost))
        model.learn_one(x, y)
    return out


def auc_of(scored: list) -> float:
    if not scored:
        return float("nan")
    s = np.array([a for a, _b, _c, _d in scored])
    y = np.array([b for _a, b, _c, _d in scored], dtype=bool)
    if y.all() or not y.any():
        return float("nan")
    order = np.argsort(s)
    ranks = np.empty_like(order, dtype=float)
    ranks[order] = np.arange(1, s.size + 1)
    n1, n0 = y.sum(), (~y).sum()
    return float((ranks[y].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))


def edge_of(scored: list) -> tuple[list[float], float, float, int]:
    """Mean R per score quintile, and the long-top/short-bottom trade.

    A quintile's R is signed as a long, so a working model gives a negative
    bottom and a positive top. The tradable number is the two ends taken in
    their own directions with cost charged on both.
    """
    if len(scored) < BUCKETS * 40:
        return ([float("nan")] * BUCKETS, float("nan"), float("nan"), len(scored))
    order = sorted(scored, key=lambda row: row[0])
    size = len(order) // BUCKETS
    per = []
    for b in range(BUCKETS):
        chunk = order[b * size : (b + 1) * size if b < BUCKETS - 1 else len(order)]
        per.append(float(np.mean([fwd for _s, _y, fwd, _c in chunk])))
    bottom = order[:size]
    top = order[-size:]
    nets = [-fwd - cost for _s, _y, fwd, cost in bottom]
    nets += [fwd - cost for _s, _y, fwd, cost in top]
    arr = np.array(nets)
    mean = float(np.mean(arr))
    se = float(np.std(arr, ddof=1) / np.sqrt(len(arr)))
    return (per, mean, mean / se if se > 0 else 0.0, len(arr))


def report(label: str, scored: list) -> tuple[float, float]:
    a = auc_of(scored)
    per, mean, t, n = edge_of(scored)
    cells_txt = "".join(f"{v:>+8.3f}" for v in per)
    print(f"    {label:24s}{len(scored):>8,d}{a:>8.4f}{cells_txt}{mean:>+9.4f}{t:>7.1f}{n:>8,d}")
    return (a, mean)


HEAD = (
    f"    {'arm':24s}{'rows':>8s}{'AUC':>8s}"
    + "".join(f"{f'q{b + 1}':>8s}" for b in range(BUCKETS))
    + f"{'netR':>9s}{'t':>7s}{'trades':>8s}"
)


def main() -> None:
    print(
        "\n##### FuzzyCandlesticks as a short-horizon feature, swept and controlled #####\n"
        "label: does the next move go up. trade: long the top quintile, short the\n"
        "bottom, entered at the next bar's open, held h bars, cost charged on both.\n"
        "q1..q5 are mean forward R by score quintile, signed as a long, cost-free -\n"
        "a working model gives a negative q1 and a positive q5.\n"
    )
    loaded: dict[str, tuple[Series, Series, np.ndarray, np.ndarray]] = {}
    print(f"  {'clock':6s}{'bars':>9s}{'span':>26s}{'ATR/close':>11s}{'cost in R':>11s}")
    for feed in FEEDS:
        s = bars_of(feed)
        if s is None:
            print(f"  {feed.label:6s} not in {feed.catalogue}")
            continue
        t = twin(s, block=BLOCK, seed=SEED)
        unit_s = atr(s)
        unit_t = atr(t)
        loaded[feed.label] = (s, t, unit_s, unit_t)
        rel = float(np.nanmedian(unit_s / s.close))
        a = dt.datetime.fromtimestamp(int(s.ts[0]) / 1e9, dt.UTC).date()
        b = dt.datetime.fromtimestamp(int(s.ts[-1]) / 1e9, dt.UTC).date()
        print(
            f"  {feed.label:6s}{len(s.close):>9,d}{f'{a} to {b}':>26s}"
            f"{rel:>11.5f}{COST_REL / rel:>11.3f}"
        )
    print(
        "\n  The cost column is the whole constraint on scalping: a feature has to\n"
        "  move the next few bars by more than that, in ATR, before it is a trade."
    )

    grid = cells()
    best: dict[str, tuple[str, float]] = {}
    for clock in ("5m", "15m"):
        if clock not in loaded:
            continue
        s, t, unit_s, _unit_t = loaded[clock]
        print(f"\n{'=' * 118}\n===== {clock}: the whole grid at h={GRID_H}, real only =====")
        print(HEAD)
        for name, cell in grid.items():
            cols = features_for(s, cell, composed=name in ("composed", "both"))
            rows = samples(cols, s, unit_s, GRID_H, COST_REL)
            _a, mean = report(name, online(rows))
            if np.isfinite(mean) and (clock not in best or mean > best[clock][1]):
                best[clock] = (name, mean)
        if clock in best:
            print(f"\n  best by net R: {best[clock][0]} at {best[clock][1]:+.4f}")

    print(f"\n{'=' * 118}\n===== the winners, against the twin, at every horizon =====")
    for clock in ("5m", "15m", "4h"):
        if clock not in loaded:
            continue
        pick = best.get(clock) or best.get("15m")
        if pick is None:
            continue
        name = pick[0]
        cell = grid[name]
        s, t, unit_s, unit_t = loaded[clock]
        composed = name in ("composed", "both")
        cols_s = features_for(s, cell, composed=composed)
        cols_t = features_for(t, cell, composed=composed)
        print(f"\n  --- {clock}, {name} ---")
        print(HEAD)
        for horizon in HORIZONS:
            report(f"h={horizon} real", online(samples(cols_s, s, unit_s, horizon, COST_REL)))
            report(f"h={horizon} twin", online(samples(cols_t, t, unit_t, horizon, COST_REL)))


def models_main() -> None:
    """The same features through five model families, real against the twin.

    Stage one is the middle clock, 15m, where every family is affordable.
    Stage two takes the rest. The feature set is `both` - the three-period
    fuzzy stack plus the five composed indicators - because that is the
    richest encoding on offer and the one a tree has most to find in.
    """
    print(
        "\n##### the same fuzzy features through five model families #####\n"
        "a linear model on ordinals reads only a monotone effect; an impulse candle\n"
        "is a conjunction. a tree can represent one, so a logistic null is not\n"
        "evidence the encoding is empty. identical predict-then-learn protocol for\n"
        "every family, with the block-shuffled twin beside each.\n"
    )
    cell = cells()["both"]
    loaded = {}
    for feed in FEEDS:
        got = bars_of(feed)
        if got is None:
            continue
        shuf = twin(got, block=BLOCK, seed=SEED)
        loaded[feed.label] = (got, shuf, atr(got), atr(shuf))

    best: tuple[str, float] | None = None
    for clock in ("15m", "5m", "4h"):
        if clock not in loaded:
            continue
        real, shuf, unit_r, unit_t = loaded[clock]
        families = tuple(MODELS) if clock != "5m" else FAST
        rows_r = samples(features_for(real, cell, composed=True), real, unit_r, GRID_H, COST_REL)
        rows_t = samples(features_for(shuf, cell, composed=True), shuf, unit_t, GRID_H, COST_REL)
        print(f"\n{'=' * 118}\n===== {clock}, feature set `both`, h={GRID_H} =====")
        if clock == "5m":
            print("  (adaboost and the forest left out here on compute, not on principle)")
        print(HEAD)
        for family in families:
            _a, mean = report(f"{family} real", online(rows_r, family))
            report(f"{family} twin", online(rows_t, family))
            if clock == "15m" and np.isfinite(mean) and (best is None or mean > best[1]):
                best = (family, mean)
    if best:
        print(f"\n  best family on 15m by net R: {best[0]} at {best[1]:+.4f}")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "models":
        models_main()
    else:
        main()
