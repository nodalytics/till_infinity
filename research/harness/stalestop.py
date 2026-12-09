"""Does an ATR-sized stop get swept because its own sizing window is stale?

    SEQLAB=$HOME/till_infinity/data/seqlab OMP_NUM_THREADS=1 \
      .venv/bin/python research/harness/stalestop.py

`anticipating.md` closed the trade-outcome question: no look-back feature
separates a take-profit from a stop-loss once volatility is conditioned on,
and the closest feature to this one - `rngratio` - read **0.503-0.511 within
strata with the walk arm at 0.438**, so the shuffled series carried more of
the effect than the market did.

This asks a different question, and the difference is the point. Every stop in
that study was sized in **ATR units**, and ATR is backward-looking. So the
untested claim is not "will this trade win" but **"was the stop sized on a
scale that has already moved"** - which is the mechanism behind
`fade-to-value-loses-on-the-entry-not-the-target`, where 62% stop out in seven
minutes.

**Why the obvious version of this is arithmetic.** A larger anticipated scale
means a wider realised range means the stop is touched sooner, by
construction. That relationship needs no market to exist, which is why the
walk arm here is not a formality: `shuffled-twin-names-the-mechanical-
observables`. The feature is therefore a **ratio of two windows** - recent
scale over the scale that sized the stop - and not a scale level. A level is
`relvol`, already read at 0.501 within strata.

So the reading that would earn its place says the stop is **stale-tight**, and
it has to say it on the real series and not on the walk.
"""

from __future__ import annotations

import glob
import os
import statistics as st
from concurrent.futures import ProcessPoolExecutor

import numpy as np

from lookbacks import (
    MIN_BARS,
    STRATA,
    atr,
    auc,
    label,
    point_of,
    walk_of,
)

SEQLAB = os.environ.get("SEQLAB", ".data/seqlab")

#: Bars the stop has to survive. One bar is the resolution floor: inside a
#: single bar which barrier came first is unknowable, and `label` gives the
#: tie to the stop, so K=1 is partly definitional and is reported to show the
#: definitional end of the scale rather than to be believed.
SURVIVE = (1, 2, 4)

#: The window that sizes the stop. Fixed, because the whole claim is about
#: this window being stale.
SIZING = 14

#: Shorter windows, read against `SIZING`. A ratio above 1.0 says recent
#: scale has outrun the scale the stop was set from.
RECENT = (3, 7)

#: Stop distances in ATR units, matching the study this extends.
TARGETS = (0.5, 1.0, 2.0)

#: Far enough that the reward leg cannot resolve first and the label reduces
#: to "did the stop get hit". 100 ATR is unreachable inside four bars.
UNREACHABLE = 100.0


def stale(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> dict[str, np.ndarray]:
    """Recent scale over the scale that sized the stop. Knowable at the close."""
    base = atr(high, low, close, SIZING)
    out: dict[str, np.ndarray] = {}
    for span in RECENT:
        quick = atr(high, low, close, span)
        out[f"stale{span}"] = np.divide(
            quick, np.where(base > 0, base, 1.0), out=np.ones_like(base), where=base > 0
        )
    #: The level, carried as the incumbent it has to beat rather than as a
    #: second idea: `relvol` is what `anticipating.md` read at 0.501 within
    #: strata, so a stale-stop reading that only restates it has added nothing.
    out["relvol14"] = np.divide(base, close, out=np.zeros_like(base), where=close > 0)
    return out


def one_feed(path: str) -> list[tuple]:
    z = np.load(path)
    name = os.path.basename(path).split(".")[0]
    close = z["close"].astype(np.float64)
    if len(close) < MIN_BARS:
        return []
    point = point_of(close)
    spread = z["spread"].astype(np.float64) * point if "spread" in z else np.zeros_like(close)
    rng = np.random.default_rng(13)

    rows: list[tuple] = []
    for arm in ("real", "walk"):
        if arm == "real":
            bars = {
                "close": close,
                "high": z["high"].astype(np.float64),
                "low": z["low"].astype(np.float64),
            }
            sp = spread
        else:
            w = walk_of(close, rng)
            reach = (z["high"] - z["low"]).astype(np.float64)[: len(w)]
            bars = {"close": w, "high": w + reach / 2.0, "low": w - reach / 2.0}
            sp = spread[: len(w)]
        bid_h, bid_l = bars["high"], bars["low"]
        ask_h, ask_l = bid_h + sp, bid_l + sp
        feats = stale(bid_h, bid_l, bars["close"])
        a14 = atr(bid_h, bid_l, bars["close"], SIZING)
        #: **The arm's own length.** A block shuffle returns up to BLOCK-1
        #: bars short of the real series, and bounding this loop by
        #: `len(close)` reads past the end of the walk without raising.
        span = len(bars["close"])
        assert len(a14) == span and len(sp) == span, "arm lengths must agree"
        for key, value in feats.items():
            assert len(value) == span, f"{key} must match the arm"
        warm = max(SIZING, max(RECENT)) * 3

        for keep in SURVIVE:
            for mult in TARGETS:
                taken: list[tuple] = []
                #: Spaced by the window, so no two labels share a bar.
                for i in range(warm, span - keep - 1, max(keep, 2)):
                    unit = a14[i] * mult
                    if unit <= 0:
                        continue
                    entry_buy = bars["close"][i] + sp[i]
                    res, _ = label(
                        bid_h,
                        bid_l,
                        ask_h,
                        ask_l,
                        i,
                        entry_buy,
                        unit * UNREACHABLE,
                        unit,
                        keep,
                        True,
                    )
                    taken.append((i, res))
                if len(taken) < 300:
                    continue
                idx = np.array([t[0] for t in taken])
                swept = np.array([t[1] == "SL" for t in taken], dtype=bool)
                #: A label with no variation carries no AUC.
                if swept.all() or not swept.any():
                    continue
                vol = feats["relvol14"][idx]
                edges = np.quantile(vol, np.linspace(0, 1, STRATA + 1)[1:-1])
                band = np.digitize(vol, edges)
                for key, value in feats.items():
                    series = value[idx]
                    pooled = auc(series, swept)
                    inner: list[float] = []
                    for b in range(STRATA):
                        m = band == b
                        if m.sum() < 100 or swept[m].all() or not swept[m].any():
                            continue
                        inner.append(auc(series[m], swept[m]))
                    within = st.fmean(inner) if inner else float("nan")
                    rows.append(
                        (
                            name,
                            arm,
                            keep,
                            mult,
                            key,
                            len(taken),
                            float(swept.mean()),
                            pooled,
                            within,
                        )
                    )
    return rows


def main() -> int:
    paths = sorted(glob.glob(os.path.join(SEQLAB, "*.npz")))
    if not paths:
        print(f"no feeds under {SEQLAB}")
        return 1
    print(f"stale-stop survivability | {len(paths)} feeds | survive {SURVIVE} bars")
    print(f"sizing window {SIZING} | recent {RECENT} | stops {TARGETS} x ATR\n")
    rows: list[tuple] = []
    with ProcessPoolExecutor() as pool:
        for got in pool.map(one_feed, paths):
            rows.extend(got)
    if not rows:
        print("no feed produced a labelled sample")
        return 1

    print(
        f"{'feature':<10} {'keep':>4} {'stop':>5} {'arm':>5} {'n':>8} "
        f"{'swept':>6} {'pooled':>7} {'within':>7}"
    )
    print("-" * 64)
    keys = sorted({r[4] for r in rows})
    for key in keys:
        for keep in SURVIVE:
            for mult in TARGETS:
                for arm in ("real", "walk"):
                    cut = [
                        r
                        for r in rows
                        if r[4] == key and r[2] == keep and r[3] == mult and r[1] == arm
                    ]
                    if not cut:
                        continue
                    n = sum(r[5] for r in cut)
                    swept = st.fmean([r[6] for r in cut])
                    pooled = st.fmean([r[7] for r in cut])
                    inner = [r[8] for r in cut if r[8] == r[8]]
                    within = st.fmean(inner) if inner else float("nan")
                    print(
                        f"{key:<10} {keep:>4} {mult:>5.1f} {arm:>5} {n:>8} "
                        f"{swept:>6.3f} {pooled:>7.4f} {within:>7.4f}"
                    )
    print("\nThe real arm has to beat 0.5 WITHIN strata and the walk arm has to")
    print("fail to. A walk that tracks the real arm says geometry; a walk that")
    print("deviates further says the market has less structure than its shuffle.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
