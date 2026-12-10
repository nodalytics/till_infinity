"""The one positive arm in the fuzzy line, decomposed and controlled properly.

`fuzzy_grid.py models` swept five model families over the fuzzy ordinals and
the five composed indicators. Four of them lost money. **Gaussian naive Bayes
did not**, and it is the only arm in the whole fuzzy line with positive net R:
on 15m at a four-bar horizon it read AUC 0.5219 and +0.0180 R after cost,
with a monotone quintile spread of 0.11 ATR against a 0.033 ATR round trip.

That is interesting for a specific reason. Logistic regression and a Hoeffding
tree both **missed** it, at 0.5093 and 0.5094, and a linear model on ordinals
can only read a monotone effect in each column separately. Naive Bayes fits a
class-conditional distribution per column instead, so it can represent "this
column is extreme in **either** direction", which is what a candle shape
mostly is.

Two things then had to be checked before any of it meant anything, and both
passed:

* **The valid twin.** The block-30 twin that `fuzzy_grid.py` used is not a
  control for a four-bar forward return - about 87% of 4-step pairs are
  intra-block and survive the permutation. Re-run with **block 1**, whole bars
  shuffled singly so every bar shape stays real and no adjacent pair lives,
  the twin reads **AUC 0.4966 and -0.0283 R**. Exactly chance. So the signal
  is not bar geometry; it needs the real order of bars.
* **Chronological halves.** First half AUC 0.5214 at +0.0115 R, second half
  0.5225 at +0.0307. Both positive, the AUC stable to a thousandth, and the
  quintile monotonicity holding in each.

## What this file is for, and the three ways it can still die

The result is **not** a finding yet. Its t is 1.7, which does not clear 2; it
was the best of five families on one clock, so one degree of search freedom is
unaccounted for; and `direction-is-closed-not-just-null` is the standing prior
that direction work on this desk finds planted drifts and earns 2% of a
spread. So:

1. **Decomposition.** The feature set was fuzzy *and* composed together. If
   the edge sits entirely in the composed indicators - ATR-relative body,
   `VolatilityRatio`, `KeltnerPosition`, Donchian position, `Swings` - then
   `FuzzyCandlesticks` is redundant, which is what the logistic sweep already
   suggested when `composed` alone scored the highest AUC in its table. Three
   feature sets are run separately: fuzzy only, composed only, both.
2. **Other clocks.** An edge that exists only at 15m, with 5m and 4h run
   through the same code, is a 1-in-3 coincidence rather than a mechanism.
3. **The twin, on every arm.** Block 1, every time, printed beside its real
   arm rather than once at the end.

`fit-on-the-edge-not-the-score` governs the reading: the AUC column is
diagnostic and the net R column is the result. An arm that gains AUC and loses
money has found the mechanical part of its label.
"""

from __future__ import annotations

import sys
import warnings
from pathlib import Path

warnings.filterwarnings("ignore")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from five_theories import atr, twin  # noqa: E402
from fuzzy_grid import (  # noqa: E402
    COST_REL,
    FEEDS,
    GRID_H,
    HEAD,
    SEED,
    THRESHOLDS,
    bars_of,
    features_for,
    online,
    report,
    samples,
)

#: The three feature sets, so the fuzzy part can be charged or acquitted.
SETS = {
    "fuzzy only": ([(p, THRESHOLDS["default"]) for p in (10, 30, 100)], False),
    "composed only": ([], True),
    "both": ([(p, THRESHOLDS["default"]) for p in (10, 30, 100)], True),
}
#: The family under test, and the linear baseline that missed it.
FAMILIES = ("gaussian nb", "logistic")


def halves(label: str, scored: list) -> None:
    half = len(scored) // 2
    report(f"{label} 1st half", scored[:half])
    report(f"{label} 2nd half", scored[half:])


def main() -> None:
    print(
        "\n##### the naive-Bayes arm, decomposed, with a block-1 twin on every row #####\n"
        f"horizon {GRID_H} bars, cost charged, non-overlapping samples. the twin\n"
        "shuffles whole bars singly: every bar shape stays real, no adjacent pair\n"
        "survives, which is the only valid null for a forward return.\n"
    )
    for feed in FEEDS:
        s = bars_of(feed)
        if s is None:
            continue
        unit = atr(s)
        shuf = twin(s, block=1, seed=SEED)
        unit_t = atr(shuf)
        print(f"\n{'=' * 118}\n===== {feed.label}: {len(s.close):,} bars =====")
        for set_name, (cell, composed) in SETS.items():
            cols_r = features_for(s, cell, composed=composed)
            cols_t = features_for(shuf, cell, composed=composed)
            rows_r = samples(cols_r, s, unit, GRID_H, COST_REL)
            rows_t = samples(cols_t, shuf, unit_t, GRID_H, COST_REL)
            print(f"\n  --- {set_name}, {len(cols_r)} columns ---")
            print(HEAD)
            for family in FAMILIES:
                scored = online(rows_r, family)
                report(f"{family} real", scored)
                report(f"{family} twin b=1", online(rows_t, family))
                if family == "gaussian nb":
                    halves(family, scored)


if __name__ == "__main__":
    main()
