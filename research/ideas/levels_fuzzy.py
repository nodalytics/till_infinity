"""A fuzzy candle shape *at* a level: the one conjunction neither line tested.

Two lines of work on this desk have each ended in a null, and neither has ever
met the other.

* [`levels-papers.md`](../docs/levels-papers.md),
  [`excursion.md`](../docs/excursion.md) and
  [`touch-classification.md`](../docs/touch-classification.md): a level touch
  bounces about 78% of the time, no exit geometry out of 42 pairs captures it,
  the direction is predictable at AUC 0.87 and worth negative R, and the money
  is not predictable at all.
* [`fuzzy-candles.md`](../docs/fuzzy-candles.md) and
  [`pin-bars.md`](../docs/pin-bars.md): candle geometry carries real
  information about the next few bars, worth almost exactly the spread, and
  the one candidate it produced read -0.0246 on instruments it had not been
  found on.

**Both are marginal results, and a marginal null does not rule out an
interaction.** The classical price-action claim is not "pin bars reverse" or
"levels hold"; it is that a pin bar *rejecting a level* reverses - the wick
pierces the level, the body closes back, and the rejection is the signal. That
conjunction cannot be seen by a search over candle shapes that ignores where
price is, nor by a search over levels that ignores what the touching bar
looked like. It is the obvious thing to test next and it has not been tested.

## The hypothesis, sharply

At a zone touch, a bar whose **long wick points into the level** and whose
small body closes back **out of** it is a rejection, and should bounce more
than the average touch. A bar whose long wick points *away* from the level is
the opposite shape in the same place and is the natural control: same zone,
same bar grading, wick on the wrong side.

## Why the marginals have to be printed, and this is the whole design

An interaction claim is a claim that the joint differs from what the parts
predict, so the parts have to be on the page. Four rows, every time:

1. **every touch** - the level marginal, which is where the 78% comes from
2. **rejection touches** - long wick into the level, body closing out
3. **wrong-way touches** - long wick away from the level, the shape control
4. the same three on a **block-shuffled twin**

A rejection rate above the base is nothing on its own; the base is already
0.78. It has to beat row 1, beat row 3, and beat the twin's row 2. Anything
that only beats row 1 is a restatement of "this bar is in a zone".

## The twin, and why 30-bar blocks are right here and were wrong this morning

`a-block-shuffle-needs-blocks-no-longer-than-the-horizon` records a 30-bar
block twin reproducing 22 of 24 significant buckets in a **forward-return**
test, because two bars four apart are almost always inside the same block. The
rule is that the block must follow the question.

Here the question is about a level's whole life - how many bars ago it formed,
how often it has been tested - so the relevant span is hundreds of bars and a
30-bar block destroys the ordering that matters while keeping the volatility
clustering that the mechanical alternative lives in. That clustering is not a
detail: on the deep 15m series it is exactly what turned Chung and Bellotti's
prior-test gradient from a finding into an artefact, once the twin was strong
enough to carry it.

## Cost, and the reason this is run on 4h as well

The fade is priced with a one-ATR stop and a two-ATR target, so its breakeven
win rate is 0.333 before cost and the measured rate goes beside it -
`a-fade-win-rate-is-structural`. A four-bar hold with no stop is priced too,
since that is the geometry `excursion.md` found the level bound with.

15m costs 0.033 ATR a round trip and 4h costs 0.006. Every candle-geometry
effect measured on this desk has come out at about the size of the 15m spread,
so 4h is where one of that size would actually pay, and 4h is the clock every
arm so far has found null. Both are run.
"""

from __future__ import annotations

import sys
import warnings
from pathlib import Path

import numpy as np

warnings.filterwarnings("ignore")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from excursion import (  # noqa: E402
    ATR_SPAN,
    PATIENCE,
    SWING_WINDOW,
    frame,
    origin_zones,
    swing_zones,
)
from nautilus_trader.persistence.catalog import ParquetDataCatalog  # noqa: E402
from pin_bars import PERIOD, THRESHOLDS  # noqa: E402

from nautilus_trader.indicators.fuzzy_candlesticks import FuzzyCandlesticks  # noqa: E402

COST_REL = 1.756e-05
BLOCK = 30
SEED = 20261210
#: A pin bar, as `pin_bars.py` pre-registered it: small body, one large wick,
#: nothing the other side.
BODIES = {0, 1}
LONG_WICK = {3}
OTHER_WICK = {0, 1}
STOP_ATR = 1.0
TARGET_ATR = 2.0
HOLD = 4
CLOCKS = (
    ("4-HOUR-LAST-EXTERNAL", "4h", "deep-eurusd", "deep-eurusd-shuffled"),
    ("15-MINUTE-LAST-EXTERNAL", "15m", "deep-eurusd-15m", "deep-eurusd-15m-shuffled"),
)


def graded(open_, high, low, close) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    ind = FuzzyCandlesticks(PERIOD, *THRESHOLDS)
    n = len(close)
    body = np.full(n, -1)
    upper = np.full(n, -1)
    lower = np.full(n, -1)
    for i in range(n):
        ind.update_raw(float(open_[i]), float(high[i]), float(low[i]), float(close[i]))
        if not ind.initialized:
            continue
        vec = ind.vector
        body[i] = int(vec[2])
        upper[i] = int(vec[3])
        lower[i] = int(vec[4])
    return body, upper, lower


def touches(open_, high, low, close, atr_v, cost_r, zones, grades, start):
    """Every resolved zone touch, tagged with the touching bar's shape."""
    body, upper, lower = grades
    n = len(close)
    out: list[dict] = []
    i = start
    inside_until = -1
    while i < n - HOLD - 2:
        zone = zones.get(i)
        if zone is None or i < inside_until:
            i += 1
            continue
        lo, hi, _key = zone
        if not (low[i] <= hi and high[i] >= lo):
            i += 1
            continue
        prev = close[i - 1]
        if lo <= prev <= hi:
            i += 1
            continue
        from_below = prev < lo
        unit = atr_v[i]
        if unit <= 0 or not np.isfinite(cost_r[i]) or body[i] < 0:
            i += 1
            continue
        bounced = None
        left = None
        for j in range(i, min(i + PATIENCE, n - 2)):
            through = close[j] > hi if from_below else close[j] < lo
            back = close[j] < lo if from_below else close[j] > hi
            if through:
                bounced, left = False, j
                break
            if back:
                bounced, left = True, j
                break
        if bounced is None:
            i += 1
            continue

        # The fade: price came from below so the zone is resistance, and the
        # rejection a bull wick would signal points down.
        side = -1.0 if from_below else 1.0
        # A rejection pierces the level and closes back out of it. Coming from
        # below, the level is above, so the piercing wick is the **upper** one.
        into = upper[i] if from_below else lower[i]
        away = lower[i] if from_below else upper[i]
        pin = body[i] in BODIES and into in LONG_WICK and away in OTHER_WICK
        wrong = body[i] in BODIES and away in LONG_WICK and into in OTHER_WICK

        entry = float(open_[i + 1])
        stop = entry - side * STOP_ATR * unit
        target = entry + side * TARGET_ATR * unit
        net = np.nan
        for j in range(i + 1, min(i + 1 + PATIENCE, n)):
            hit_stop = low[j] <= stop if side > 0 else high[j] >= stop
            hit_target = high[j] >= target if side > 0 else low[j] <= target
            if hit_stop:
                net = -STOP_ATR - cost_r[i]
                break
            if hit_target:
                net = TARGET_ATR - cost_r[i]
                break
        held = (
            side * (float(open_[i + 1 + HOLD]) - entry) / unit - cost_r[i]
            if i + 1 + HOLD < n
            else np.nan
        )
        out.append(
            {"bounced": bool(bounced), "fade": net, "held": held, "pin": pin, "wrong": wrong}
        )
        inside_until = left + 1
        i = left + 1
    return out


def line(label: str, rows: list[dict]) -> None:
    if len(rows) < 30:
        print(f"    {label:28s}{len(rows):>7d}   too few")
        return
    bounce = float(np.mean([r["bounced"] for r in rows]))
    sd = float(np.sqrt(bounce * (1 - bounce) / len(rows)))
    fades = np.array([r["fade"] for r in rows if np.isfinite(r["fade"])])
    helds = np.array([r["held"] for r in rows if np.isfinite(r["held"])])
    cells = ""
    for arr in (fades, helds):
        if len(arr) < 30:
            cells += f"{'-':>9s}{'-':>7s}"
            continue
        mean = float(np.mean(arr))
        se = float(np.std(arr, ddof=1) / np.sqrt(len(arr)))
        cells += f"{mean:>+9.3f}{mean / se if se > 0 else 0.0:>7.1f}"
    print(f"    {label:28s}{len(rows):>7d}{bounce:>9.3f}{sd:>7.3f}{cells}")


HEAD = (
    f"    {'arm':28s}{'n':>7s}{'p(bnc)':>9s}{'sd':>7s}"
    f"{'fade R':>9s}{'t':>7s}{'held R':>9s}{'t':>7s}"
)


def main() -> None:
    print(
        "\n##### a fuzzy shape at a level: the marginals, then the conjunction #####\n"
        "a rejection pierces the level with its long wick and closes back out. the\n"
        "wrong-way row is the same grading with the wick on the other side, in the\n"
        f"same zones. fade is {STOP_ATR} ATR stop / {TARGET_ATR} target, breakeven\n"
        f"win 0.333; held is a {HOLD}-bar hold with no stop. cost charged at "
        f"{COST_REL:.3e}.\n"
    )
    for spec, label, real_dir, twin_dir in CLOCKS:
        for arm, folder in (("real", real_dir), ("twin b=30", twin_dir)):
            cat = ParquetDataCatalog(str(Path.home() / "till-data" / folder))
            got = frame(cat, spec, COST_REL)
            if got is None:
                print(f"  {label} {arm}: nothing in {folder}")
                continue
            open_, high, low, close, atr_v, cost_r = got
            grades = graded(open_, high, low, close)
            start = max(ATR_SPAN + 2, SWING_WINDOW + 1, PERIOD + 2)
            builders = {
                "swing": swing_zones(high, low, close, window=SWING_WINDOW),
                # `excursion.origin_zones` always folds overlapping zones - merging is
                # not optional there, because without it "fresh" means
                # "redrawn over tested ground" and 9,259 touches became 308.
                "origin": origin_zones(open_, high, low, close, atr_v),
            }
            print(f"\n{'=' * 96}\n===== {label}, {arm}: {len(close):,} bars =====")
            for name, zones in builders.items():
                rows = touches(open_, high, low, close, atr_v, cost_r, zones, grades, start)
                if not rows:
                    continue
                print(f"\n  {name}")
                print(HEAD)
                line("every touch", rows)
                line("rejection (wick into)", [r for r in rows if r["pin"]])
                line("wrong way (wick away)", [r for r in rows if r["wrong"]])
                line("neither", [r for r in rows if not r["pin"] and not r["wrong"]])


if __name__ == "__main__":
    main()
