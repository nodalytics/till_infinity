"""One twin draw is a null point; this builds the null distribution.

Every levels and fuzzy study on this desk used a single shuffled catalogue at
`SEED = 20261210`, and then read "real 0.788 against shuffled 0.774" as though
0.774 were the null's value. It is one draw from it. With one draw there is no
standard error on the comparison, so a gap of +0.014 cannot be told from a gap
of 0.000, and the published conclusion that the Chung and Bellotti gradient is
clustering rests on a comparison whose own error was never measured.

Two statistics, both on the same 15m swing detector `levels_papers.py` uses, so
`null-structure-claims-on-the-same-detector` holds:

  slope  last bucket's bounce rate minus the first's. This is the paper's
         claim - the rate *rises* with prior tests - and the one the single
         twin was used to refute.
  level  the mean bounce rate over all buckets. This is a different and
         smaller claim: a uniform level premium, with no gradient at all. It
         was never tested, because a flat gap was read as no gap. Across the
         seven published buckets the real-minus-twin gap was positive in all
         seven (+0.006 to +0.014), which is what prompted this file.

The twin is `deep_eurusd.block_shuffle` at a sweep of seeds, re-based
multiplicatively exactly as the committed catalogue was, so the arms differ
only in the seed.
"""

from __future__ import annotations

import os

# **Before numpy, which is why every import below carries `noqa: E402`.** One
# thread per pool worker, set at import time so a forked child inherits it: a
# `Pool` initializer runs after numpy has already built its thread pool and
# cannot shrink it, and the one time this was missed the lab's load average
# reached 658. The lint exemption is the cost of the ordering being correct.
for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_v, "1")

import sys  # noqa: E402
from multiprocessing import Pool  # noqa: E402
from pathlib import Path  # noqa: E402

import numpy as np  # noqa: E402
from nautilus_trader.persistence.catalog import ParquetDataCatalog  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deep_eurusd import block_shuffle  # noqa: E402
from levels_papers import (  # noqa: E402
    ATR_SPAN,
    SWING_WINDOW,
    ema,
    swing_zones,
    touches,
    true_range,
)

CATALOGUE = os.environ.get("TILL_CATALOGUE", str(Path.home() / "till-data" / "deep-eurusd-15m"))
SPEC = os.environ.get("TILL_SPEC", "15-MINUTE-LAST-EXTERNAL")
COST_REL = float(os.environ.get("TILL_COST", "1.756e-05"))
BLOCK = int(os.environ.get("TILL_BLOCK", "30"))
SEEDS = tuple(range(int(os.environ.get("TILL_SEEDS", "40"))))
#: Seeds are independent, so the sweep is one pool over them. Each worker holds
#: its own re-based copy of the series while it runs - about 150MB at 692,632
#: bars - so the default is capped well below the core count rather than at it.
JOBS = int(os.environ.get("TILL_JOBS", str(min(16, os.cpu_count() or 1))))
PRIORS = [(k, k) for k in range(6)] + [(6, 50)]
MIN_CELL = 30


def rates(bars, cost_rel: float, *, joins: bool = False):
    """Bounce rate per prior-test bucket, and the count behind each.

    With `joins`, also the rate split by distance to the nearest block
    boundary. **The twin's boundaries are every `BLOCK` bars exactly**, because
    `block_shuffle` concatenates equal-length chunks in order, so the boundary
    index is `i % BLOCK` with no bookkeeping. A 60-bar swing window straddling
    a join spans two unrelated volatility regimes and mis-sizes gamma, which
    would depress the twin's bounce rate uniformly and manufacture exactly the
    level premium this file is testing for. If the twin's deficit sits at the
    joins, the premium is the shuffle's artefact and not the market's.
    """
    arr = np.array([[b[1], b[2], b[3], b[4]] for b in bars], dtype=float)
    open_, high, low, close = arr[:, 0], arr[:, 1], arr[:, 2], arr[:, 3]
    del open_
    atr = ema(true_range(high, low, close), ATR_SPAN)
    unit = atr / close
    cost_r = np.where(unit > 0, cost_rel / unit, np.inf)
    zones = swing_zones(high, low, close, window=SWING_WINDOW, expanding=True)
    rows = touches(high, low, close, atr, cost_r, zones, max(ATR_SPAN + 2, SWING_WINDOW + 1))
    out = np.full(len(PRIORS), np.nan)
    counts = np.zeros(len(PRIORS), dtype=int)
    for j, (lo, hi) in enumerate(PRIORS):
        cell = [r for r in rows if lo <= r["prior"] <= hi]
        counts[j] = len(cell)
        if len(cell) >= MIN_CELL:
            out[j] = sum(1 for r in cell if r["bounced"]) / len(cell)
    if not joins:
        return out, counts
    near, far = [], []
    for r in rows:
        off = int(r["bar"]) % BLOCK
        (near if min(off, BLOCK - off) <= 4 else far).append(bool(r["bounced"]))
    split = (
        (sum(near) / len(near) if near else float("nan"), len(near)),
        (sum(far) / len(far) if far else float("nan"), len(far)),
    )
    return out, counts, split


#: The series, set once in the parent before the pool forks, so every worker
#: reads the same copy-on-write pages instead of being handed 150MB down a pipe.
_SHARED: dict[str, list] = {}


def one_seed(seed: int):
    """One twin draw. Returns the seed so a pool's results stay identifiable."""
    twin, _, split = rates(block_shuffle(_SHARED["rows"], BLOCK, seed), COST_REL, joins=True)
    return seed, twin, split


def summarise(name: str, real: float, null: np.ndarray) -> None:
    """A statistic beside the null it has to beat, as a percentile and a z."""
    null = null[np.isfinite(null)]
    mu, sd = float(null.mean()), float(null.std(ddof=1))
    above = int((null >= real).sum())
    z = (real - mu) / sd if sd > 0 else float("nan")
    p = (above + 1) / (len(null) + 1)
    print(
        f"  {name:24s} real {real:+8.4f}   twin {mu:+8.4f} +- {sd:.4f} (n={len(null)})"
        f"   z {z:+6.2f}   p {p:.3f}"
    )


def main() -> None:
    bars = ParquetDataCatalog(CATALOGUE).bars(bar_types=[f"EURUSD.MT5-{SPEC}"])
    rowlist = [
        (
            int(b.ts_event),
            float(b.open),
            float(b.high),
            float(b.low),
            float(b.close),
            float(b.volume),
        )
        for b in bars
    ]
    print(f"\n######### the twin's own spread, {len(SEEDS)} seeds #########")
    print(f"{len(rowlist):,} bars from {CATALOGUE}, blocks of {BLOCK}, cost {COST_REL:.3e}")
    print(
        "\nslope = last bucket - first bucket (the paper's claim).\n"
        "level = mean rate over the buckets (a uniform premium, never tested).\n"
        "p is the share of twin draws at or above the real value, (above+1)/(n+1).\n"
    )

    real, counts = rates(rowlist, COST_REL)
    print("  prior-test buckets, real:")
    for (lo, hi), r, c in zip(PRIORS, real, counts, strict=True):
        label = f"{lo}" if lo == hi else f"{lo}-{hi}"
        print(f"    {label:>6s}  n {c:>7,d}  rate {r:.4f}")

    real_split = rates(rowlist, COST_REL, joins=True)[2]
    _SHARED["rows"] = rowlist
    print(f"\n  {len(SEEDS)} seeds over {JOBS} workers")
    if JOBS > 1:
        with Pool(JOBS) as pool:
            done = pool.map(one_seed, SEEDS, chunksize=1)
    else:
        done = [one_seed(seed) for seed in SEEDS]

    slopes, levels, per_bucket, splits = [], [], [], []
    for seed, twin, split in done:
        slopes.append(twin[-1] - twin[0])
        levels.append(float(np.nanmean(twin)))
        per_bucket.append(twin)
        splits.append(split)
        print(f"  seed {seed:3d}: slope {twin[-1] - twin[0]:+.4f}  level {np.nanmean(twin):+.4f}")

    print()
    summarise("slope", float(real[-1] - real[0]), np.array(slopes))
    summarise("level", float(np.nanmean(real)), np.array(levels))

    stack = np.vstack(per_bucket)
    print("\n  per bucket, real minus the twin mean, with the twin's own sd:")
    beaten = 0
    for j, (lo, hi) in enumerate(PRIORS):
        col = stack[:, j]
        col = col[np.isfinite(col)]
        if not len(col) or not np.isfinite(real[j]):
            continue
        mu, sd = col.mean(), col.std(ddof=1)
        hits = int((col >= real[j]).sum())
        beaten += hits == 0
        label = f"{lo}" if lo == hi else f"{lo}-{hi}"
        print(
            f"    {label:>6s}  gap {real[j] - mu:+.4f}   twin sd {sd:.4f}"
            f"   twin draws >= real: {hits}/{len(col)}"
        )
    print(
        f"\n  buckets where no twin draw reached the real rate: {beaten} of {len(PRIORS)}.\n"
        "  all seven at once is p = 2^-7 = 0.008 only if the buckets are\n"
        "  independent, which they are not - they share one series and one\n"
        "  detector - so read the slope and level rows above, not this count."
    )

    print(
        "\n  is the level premium the shuffle's own joins? bounce rate within 4\n"
        "  bars of a block boundary against the rest. the real series has no\n"
        "  boundaries, so its split is the placebo: it should show nothing."
    )
    tn = np.array([s_[0][0] for s_ in splits])
    tf = np.array([s_[1][0] for s_ in splits])
    print(
        f"    real    near {real_split[0][0]:.4f} (n {real_split[0][1]:,})"
        f"   far {real_split[1][0]:.4f} (n {real_split[1][1]:,})"
        f"   near-far {real_split[0][0] - real_split[1][0]:+.4f}"
    )
    print(
        f"    twin    near {tn.mean():.4f}   far {tf.mean():.4f}"
        f"   near-far {(tn - tf).mean():+.4f} +- {(tn - tf).std(ddof=1):.4f}"
        if len(tn) > 1
        else f"    twin    near {tn.mean():.4f}   far {tf.mean():.4f}"
    )


if __name__ == "__main__":
    main()
