"""Bounce or break, decided at the touch - the classification excursion.md bounds.

[`excursion.md`](../docs/excursion.md) closed exit geometry and left one thing
open with a number attached to it. Forty-two stop-and-target pairs on four
clocks and two level sources produced a surface indistinguishable from a
shuffled market's, while the **same trade taken only on the touches that did
bounce** earned +0.12 to +0.28 R at a four-bar hold with no stop at all,
positive on eight of eight blocks and significant on six. That is look-ahead
and it is a bound: knowing which way a touch resolves is worth several times
what the best exit geometry is worth. So the question is whether any part of
that is available *before* the touch resolves.

## The protocol, and why it is this one

Predict-then-learn in time order, one touch at a time, with `river` - the same
protocol `research/harness/bjorgum_model.py` uses, so the AUCs here are
directly comparable with the ones `bjorgum.md` reports (zone width at 0.7602
for the break, dominating six other zone features). Every score is produced
before the model has seen its own label, which is the only arrangement that
cannot leak: a train-test split chosen anywhere in a series with trending
volatility leaks the regime even when it does not leak the row.

## What is read, and the one thing deliberately not read

Nine features, all of them fixed at the close of the touch bar and therefore
available before the fill on the next one: the level's prior resolved tests
and its age, the zone's width, the one-bar `reach` into it, the six-bar `run`
into it, the bar's own `body`, how far price got inside the band (`depth`),
whether the level is above or below (`resistance`), and `vol`, this bar's ATR
against its trailing two-hundred-bar mean.

`vol` is in there for the reason `auc-is-free-on-volatility-targets` gives: a
label that correlates with volatility hands a model 0.805 on volatility alone
and 0.525 once the strata are held, so the volatility state has to be a column
a reader can see rather than something the other eight smuggle in.

**Hour of day is deliberately absent.** `seasonality-belongs-on-q` puts the
time-of-day effect on the volatility clock and never on a return, and a bounce
label is a return's close relative. It would go in only with the weekday
control that `calendar-claims-need-the-weekday-control` demands, which is its
own study.

## Why an AUC is not the answer

`fit-on-the-edge-not-the-score` records a model on this desk winning on AUC -
0.604 against the alternative - and losing on edge, +0.002 R against +0.019.
So the AUC table here is diagnostic and the **edge table is the result**: the
out-of-sample score is bucketed into quintiles, and each quintile's touches are
traded at the oracle's own geometry, a four-bar hold with no stop and the
spread charged, over the non-overlapping subset. Beside it sits the shuffled
market through the identical pipeline, because a quintile spread that a market
with no order in it also produces is the bucketing and not the market.

The last column is the one worth reading: the top quintile's mean R as a
fraction of the oracle's, which says how much of the available bound a real
classifier reached.
"""

from __future__ import annotations

import os
import sys
import warnings
from pathlib import Path

import numpy as np

warnings.filterwarnings("ignore")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from excursion import (  # noqa: E402
    ATR_SPAN,
    CATALOGUE,
    SHUFFLED,
    SWING_WINDOW,
    frame,
    origin_zones,
    paths,
    random_zones,
    score,
    spaced,
    spread_of,
    swing_zones,
)
from nautilus_trader.persistence.catalog import ParquetDataCatalog  # noqa: E402
from river import compose, linear_model, preprocessing  # noqa: E402

#: Every feature, in the order the tables print them.
FEATURES = (
    "prior",
    "age",
    "width",
    "reach",
    "run",
    "body",
    "depth",
    "resistance",
    "vol",
)
#: Touches the model learns from before any of its scores are kept. 200 is
#: `bjorgum_model.py`'s value, kept so the two files' AUCs are comparable.
BURN = 200
#: The hold the oracle arm was measured at, in bars. No stop, no target: the
#: one exit a barrier cannot manufacture, and the geometry excursion.md found
#: the bound with.
HOLD = 4
#: How many score buckets. Five keeps about 600 non-overlapping touches a
#: bucket at 15m and 1,900 at 5m.
BUCKETS = 5
#: Both labels, in the order they should be read.
#:
#: `bounce` is the question the papers ask and the one excursion.md bounded.
#: `paid` is the question a desk asks - did this touch's four-bar hold make
#: money after the spread - and it is here because the first run of this file
#: answered the first question well and lost money doing it. If p(bounce) is
#: anti-correlated with the size of the bounce, a model of the direction is
#: aimed away from the payoff, and the only way to find out is to aim a model
#: at the payoff instead.
TARGETS_OF_INTEREST = ("bounce", "paid")


def auc(scored: list[tuple[dict, float]], target: str) -> float:
    """Mann-Whitney AUC. `bjorgum_model.py`'s, so the numbers line up."""
    s = np.asarray([value for _row, value in scored])
    y = np.asarray([label_of(row, target) for row, _value in scored], dtype=bool)
    if y.size == 0 or y.all() or not y.any():
        return float("nan")
    order = np.argsort(s)
    ranks = np.empty_like(order, dtype=float)
    ranks[order] = np.arange(1, s.size + 1)
    n1, n0 = y.sum(), (~y).sum()
    return float((ranks[y].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))


def label_of(row: dict, target: str) -> bool:
    """The thing being predicted. `bounce` is the direction, `paid` the money."""
    if target == "bounce":
        return bool(row["bounced"])
    return bool(held(row) > 0.0)


def known_at(row: dict, target: str) -> int:
    """The first bar on which this row's label could have been read.

    **This is the correction that matters.** A learner taught touch `k`'s
    label at touch `k`'s own bar has been handed the future: a bounce takes up
    to `PATIENCE` bars to resolve and the four-bar return needs four bars. The
    first version of this file learned every label on sight, which inflates
    the AUC and sharpens the buckets. It does not create the negative P&L it
    found - a leak helps a model - so the finding stood either way, but the
    protocol did not.
    """
    if target == "bounce":
        return int(row["left"])
    return int(row["bar"]) + 1 + HOLD


def online(
    rows: list[dict], keys: tuple[str, ...], *, target: str = "bounce"
) -> list[tuple[dict, float]]:
    """Each touch with one score a model could have produced before it.

    Predict-then-learn in time order, with a queue: a row only enters the
    model once its own label was readable, which is `known_at`. So the score
    for a touch at bar b comes from a model that has seen the labels resolved
    strictly before b and nothing else.
    """
    model = compose.Pipeline(preprocessing.StandardScaler(), linear_model.LogisticRegression())
    out: list[tuple[dict, float]] = []
    pending: list[tuple[int, dict[str, float], bool]] = []
    taught = 0
    for row in rows:
        x = {k: row["feats"][k] for k in keys}
        pending.sort(key=lambda item: item[0])
        while pending and pending[0][0] < row["bar"]:
            _ready, px, py = pending.pop(0)
            model.learn_one(px, py)
            taught += 1
        if taught > BURN:
            out.append((row, model.predict_proba_one(x).get(True, 0.5)))
        pending.append((known_at(row, target), x, label_of(row, target)))
    return out


def held(row: dict) -> float:
    """The oracle's trade on one touch: HOLD bars, no stop, cost charged."""
    return row["net"][HOLD] - row["cost"]


def edge_table(label: str, scored: list[tuple[dict, float]]) -> None:
    """Mean R by score quintile, over the non-overlapping touches only.

    Every touch is scored, then the non-overlapping subset is taken, then that
    subset is bucketed. `spaced` is greedy earliest-first and looks at neither
    the score nor the outcome, so the selection cannot be the result.
    `overlapping-outcome-windows-leak` is why the subset is taken at all.
    """
    paired = [(value, row) for row, value in scored if HOLD in row["net"]]
    keep = spaced([r for _s, r in paired])
    index = {id(r): s for s, r in paired}
    picked = [(index[id(r)], r) for r in keep if id(r) in index]
    if len(picked) < BUCKETS * 40:
        print(f"  {label:20s}{len(picked):>7d}   too few")
        return
    picked.sort(key=lambda pair: pair[0])
    size = len(picked) // BUCKETS
    cells = []
    for b in range(BUCKETS):
        chunk = picked[b * size : (b + 1) * size if b < BUCKETS - 1 else len(picked)]
        net = np.array([held(r) for _s, r in chunk])
        rate = float(np.mean([r["bounced"] for _s, r in chunk]))
        mean, _se, t = score(net)
        cells.append(f"{rate:>7.3f}{mean:>+8.3f}{t:>6.1f}")
    print(f"  {label:20s}{len(picked):>7d}  " + "".join(cells))


def oracle_of(rows: list[dict], target: str = "bounce") -> tuple[float, float, int]:
    """The bound: the same hold on the touches whose label was True.

    For `bounce` that is the touches that bounced. For `paid` it is the
    touches whose four-bar return was positive, which is a **different and
    much higher** bound, and the honest one to measure a money model against:
    `bounce` averages the big bounces in with the small, so a model that finds
    bounces at all is not aiming at it.
    """
    keep = spaced([r for r in rows if label_of(r, target) and HOLD in r["net"]])
    net = np.array([held(r) for r in keep])
    if len(net) < 40:
        return (float("nan"), float("nan"), len(net))
    mean, _se, t = score(net)
    return (mean, t, len(net))


def main() -> None:
    cat = ParquetDataCatalog(CATALOGUE)
    cost_rel = spread_of(cat)
    print(f"\nmedian relative spread {cost_rel:.3e}")
    print(
        "\n######### bounce or break, scored at the touch, out of sample #########\n"
        f"predict-then-learn in time order, burn-in {BURN}. the trade is the oracle's:\n"
        f"{HOLD} bars, no stop, spread charged, non-overlapping touches only.\n"
    )
    clocks = (
        # 4h is here now and was not in the first run: it had 858 touches on
        # the eight-year catalogue and ran out of sample by the fourth bucket.
        # On the 1999-2026 pull it has 3.4 times that.
        ("4-HOUR-LAST-EXTERNAL", "4h"),
        ("1-HOUR-LAST-EXTERNAL", "1h"),
        ("15-MINUTE-LAST-EXTERNAL", "15m"),
        ("5-MINUTE-LAST-EXTERNAL", "5m"),
    )
    want = os.environ.get("TILL_CLOCKS", "")
    if want:
        keep = {w.strip() for w in want.split(",") if w.strip()}
        clocks = tuple(c for c in clocks if c[1] in keep)
    cost_env = os.environ.get("TILL_COST", "")
    if cost_env:
        cost_rel = float(cost_env)
        print(f"cost pinned from the environment at {cost_rel:.3e}")
    for spec, label in clocks:
        print(f"\n{'=' * 78}\n===== {label} =====")
        kept: dict[str, dict[str, list[dict]]] = {}
        for arm, source in (("real", cat), ("shuffled", ParquetDataCatalog(SHUFFLED))):
            got = frame(source, spec, cost_rel)
            if got is None:
                continue
            open_, high, low, close, atr, cost_r = got
            start = max(ATR_SPAN + 2, SWING_WINDOW + 1)
            builders = {
                "swing": swing_zones(high, low, close, window=SWING_WINDOW),
                "origin": origin_zones(open_, high, low, close, atr),
            }
            builders["swing-placebo"] = random_zones(close, builders["swing"], seed=11)
            for name, zones in builders.items():
                kept.setdefault(name, {})[arm] = paths(
                    open_, high, low, close, atr, cost_r, zones, start
                )

        for name in ("swing", "origin"):
            real = kept.get(name, {}).get("real", [])
            shuf = kept.get(name, {}).get("shuffled", [])
            placebo = kept.get("swing-placebo", {}).get("real", []) if name == "swing" else []
            if len(real) < BURN * 3:
                continue
            base = float(np.mean([r["bounced"] for r in real]))
            print(f"\n----- {name}: {len(real):,} touches, base bounce rate {base:.3f} -----")

            for target in TARGETS_OF_INTEREST:
                print(f"\n  ### target: {target}")
                print(f"  {'feature':20s}{'AUC real':>10s}{'AUC shuf':>10s}{'scored':>9s}")
                for one in (*FEATURES, "all together"):
                    keys = FEATURES if one == "all together" else (one,)
                    got = online(real, keys, target=target)
                    cell = f"  {one:20s}{auc(got, target):>10.4f}"
                    if len(shuf) > BURN * 3:
                        cell += f"{auc(online(shuf, keys, target=target), target):>10.4f}"
                    else:
                        cell += f"{'-':>10s}"
                    print(cell + f"{len(got):>9,d}")
                    if one == "all together":
                        joint_real = got

                print(
                    f"\n  the edge, by out-of-sample score quintile "
                    f"({HOLD}-bar hold, no stop)\n"
                    f"  {'arm':20s}{'n':>7s}  "
                    + "".join(f"{f'q{b + 1} bnc':>7s}{'R':>8s}{'t':>6s}" for b in range(BUCKETS))
                )
                edge_table("real", joint_real)
                if len(shuf) > BURN * 3:
                    edge_table("shuffled", online(shuf, FEATURES, target=target))
                if placebo and len(placebo) > BURN * 3:
                    edge_table("placebo", online(placebo, FEATURES, target=target))

                mean, t, n = oracle_of(real, target)
                top = [(value, row) for row, value in joint_real if HOLD in row["net"]]
                top.sort(key=lambda pair: pair[0])
                cut = top[-(len(top) // BUCKETS) :]
                # **Back into time order before spacing.** `spaced` walks a
                # list once and keeps the first row of each free window, so a
                # score-sorted list would make which touches survive a
                # function of the score - a selection on the thing under test.
                keep = spaced(sorted((r for _s, r in cut), key=lambda r: r["bar"]))
                net = np.array([held(r) for r in keep])
                if len(net) >= 40 and np.isfinite(mean) and mean != 0:
                    tm, _tse, tt = score(net)
                    print(
                        f"\n  oracle bound {mean:+.3f} R (t {t:.1f}, n {n}); "
                        f"top quintile {tm:+.3f} R (t {tt:.1f}, n {len(net)}) "
                        f"= {tm / mean:.0%} of it"
                    )


if __name__ == "__main__":
    main()
