"""What the path after a pin bar looks like, since the point return said nothing.

Every arm in the `FuzzyCandlesticks` line measured one number: the open-to-open
move over `h` bars. [`excursion.md`](../docs/excursion.md) is the file that
argued why that is not enough - a point return collapses the forward path to a
single bit, and two very different markets give the same bit. One where price
drifts half an ATR the right way and stalls, and one where it runs two ATR and
hands it all back, score identically.

So this asks the question the point return could not: after a pin bar, **what
does the path do**?

## What is already settled, and the posture this takes

[`pin-bars.md`](../docs/pin-bars.md) rejected the directional claim on three
instruments the discovery never saw: -0.0523 R at t -5.5 on 25,328 trades,
with the win rate below 0.50 *before* cost and the block-1 twin matching or
beating the real market. **That rejection stands and nothing here revisits
it.**

The narrower question left open is whether the move happens and is given back.
If maximum favourable excursion exceeds maximum adverse excursion in the
signal's direction while the close-to-close return is flat, the hypothesis is
not "pin bars predict nothing" but "pin bars predict a move that a fixed
holding period gives away" - which is an exit problem, not an absence.

Two reasons to expect nothing even so, stated before the numbers:

* `excursion.md` already ran this experiment on level touches and found the
  asymmetry real, about half mechanical, and captured by **no** geometry out
  of 42 stop-and-target pairs across four clocks. The prior is that an
  excursion asymmetry does not convert.
* A win rate under 0.50 before cost, which is what the held-out instruments
  gave, is not the signature of a move handed back. It is the signature of a
  move that goes the other way.

So this is **exploratory and post-hoc**, and anything it turns up needs its own
pre-registered test on instruments it was not found on - which is precisely
the step that killed the point-return version.

## What is measured

For every `strict` pin bar as `pin_bars.py` defines it - small body, one large
wick, nothing the other side, long lower wick long and long upper wick short -
entered at the next bar's open:

1. **Excursion quantiles in the signal's direction**, at 1, 2, 4, 8, 16 and 48
   bars: the maximum favourable move, the maximum adverse one, and the median
   of their difference. This is the shape.
2. **The signed close** at each mark, which is the point return the rest of the
   line measured, printed beside the excursions so the gap between them is
   visible rather than inferred.
3. **A first-passage grid**, but **only at barriers of one ATR and wider**.
   `a-sub-atr-barrier-measures-the-tie-rule` records a symmetric quarter-ATR
   bracket reading 0.188 below its driftless benchmark *in the shuffled market
   too*, flat across every entry delay, because one bar's range routinely
   spans both barriers and the tie rule then supplies the whole result. Those
   cells are not measurements and are left out rather than printed with a
   caveat.

Every arm against a **block-1 twin**: whole bars shuffled singly, each
re-scaled, so a pin bar in the twin is as real a pin bar as in the market and
no adjacent pair survives. The 30-bar version of this control reproduced 22 of
24 significant buckets earlier today and nearly reported a flat null.

Instruments: GBPUSD, USDJPY and XAUUSD 15m, the three the discovery never
looked at, pooled and separately, with EURUSD carried as reference and marked
as not evidence.
"""

from __future__ import annotations

import sys
import warnings
from pathlib import Path

import numpy as np

warnings.filterwarnings("ignore")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from five_theories import atr, twin  # noqa: E402
from pin_bars import (  # noqa: E402
    COSTS,
    FINE,
    HELD_OUT,
    PERIOD,
    REFERENCE,
    SEED,
    graded,
    load_csv,
)

#: Where the path is read, in bars after the fill.
MARKS = (1, 2, 4, 8, 16, 48)
HORIZON = 48
#: Stops and targets, in ATR. **Nothing below one**: see the docstring.
STOPS = (1.0, 1.5, 2.0)
TARGETS = (1.0, 1.5, 2.0, 3.0)
#: The variant under test, as `pin_bars.VARIANTS` defines it.
VARIANT = ({0, 1}, {3}, {0, 1})


def walks(s, unit: np.ndarray, cost_rel: float) -> list[dict]:
    """Every strict pin bar, with its whole forward path in ATR."""
    bodies, longs, others = VARIANT
    body, upper, lower = graded(s)
    n = len(s.close)
    out: list[dict] = []
    i = PERIOD + 2
    while i < n - HORIZON - 2:
        if body[i] < 0 or not np.isfinite(unit[i]) or unit[i] <= 0:
            i += 1
            continue
        hammer = body[i] in bodies and lower[i] in longs and upper[i] in others
        star = body[i] in bodies and upper[i] in longs and lower[i] in others
        if hammer == star:
            i += 1
            continue
        side = 1.0 if hammer else -1.0
        entry = float(s.open[i + 1])
        scale = float(unit[i])
        fav_at: dict[int, float] = {}
        adv_at: dict[int, float] = {}
        net_at: dict[int, float] = {}
        first: dict[float, int] = {}
        rmax_f = rmax_a = 0.0
        for step, j in enumerate(range(i + 1, min(i + 1 + HORIZON, n)), start=1):
            if side > 0:
                up = (float(s.high[j]) - entry) / scale
                down = (entry - float(s.low[j])) / scale
            else:
                up = (entry - float(s.low[j])) / scale
                down = (float(s.high[j]) - entry) / scale
            rmax_f = max(rmax_f, up)
            rmax_a = max(rmax_a, down)
            for distance in sorted({*STOPS, *TARGETS}):
                if distance not in first and rmax_f >= distance:
                    first[distance] = step
                if -distance not in first and rmax_a >= distance:
                    first[-distance] = step
            if step in MARKS:
                fav_at[step] = rmax_f
                adv_at[step] = rmax_a
                net_at[step] = side * (float(s.close[j]) - entry) / scale
        out.append(
            {
                "side": side,
                "cost": cost_rel / (scale / float(s.close[i])),
                "fav": fav_at,
                "adv": adv_at,
                "net": net_at,
                "first": first,
            }
        )
        i += HORIZON
    return out


def shape(label: str, rows: list[dict]) -> None:
    if len(rows) < 40:
        print(f"  {label:26s}{len(rows):>7d}   too few")
        return
    print(f"  {label:26s}{len(rows):>7d}")
    print(
        f"    {'bars':>5s} | {'fav p50':>9s}{'adv p50':>9s}{'fav-adv':>9s} | "
        f"{'close R':>9s}{'t':>7s}"
    )
    for mark in MARKS:
        fav = np.array([r["fav"][mark] for r in rows if mark in r["fav"]])
        adv = np.array([r["adv"][mark] for r in rows if mark in r["adv"]])
        net = np.array([r["net"][mark] - r["cost"] for r in rows if mark in r["net"]])
        if len(fav) < 40:
            continue
        f50, a50 = float(np.median(fav)), float(np.median(adv))
        mean = float(np.mean(net))
        se = float(np.std(net, ddof=1) / np.sqrt(len(net)))
        t = mean / se if se > 0 else 0.0
        print(f"    {mark:>5d} | {f50:>9.3f}{a50:>9.3f}{f50 - a50:>+9.3f} | {mean:>+9.4f}{t:>7.1f}")


def surface(label: str, rows: list[dict]) -> None:
    """P(target first | resolved) against the driftless benchmark, one ATR up."""
    if len(rows) < 40:
        return
    print(f"\n  {label}: P(target first | resolved) minus stop/(stop+target)")
    print("    " + f"{'stop':>6s}" + "".join(f"{t:>9.2f}" for t in TARGETS))
    for stop in STOPS:
        cells = []
        for target in TARGETS:
            hits = resolved = 0
            nets = []
            for r in rows:
                tf = r["first"].get(target)
                ta = r["first"].get(-stop)
                if tf is None and ta is None:
                    nets.append(r["net"][MARKS[-1]] - r["cost"])
                    continue
                resolved += 1
                if ta is None or (tf is not None and tf < ta):
                    hits += 1
                    nets.append(target - r["cost"])
                else:
                    nets.append(-stop - r["cost"])
            if resolved < 40:
                cells.append("        -")
                continue
            cells.append(f"{hits / resolved - stop / (stop + target):>+9.3f}")
        print(f"    {stop:>6.2f}" + "".join(cells))


def main() -> None:
    print(
        "\n##### the path after a pin bar, since the point return said nothing #####\n"
        "strict pin bars, filled at the next bar's open. fav and adv are the median\n"
        "maximum favourable and adverse excursion in the signal's own direction, in\n"
        "ATR. `close R` is the point return the rest of the line measured, net of\n"
        "cost, printed beside them. barriers start at one ATR because anything\n"
        "tighter measures this file's own tie rule.\n"
    )
    pooled: list[dict] = []
    pooled_twin: list[dict] = []
    for sym in (*HELD_OUT, *REFERENCE):
        path = FINE / f"{sym.lower()}_15m_broker.csv.gz"
        if not path.exists():
            continue
        s = load_csv(path)
        unit = atr(s)
        shuf = twin(s, block=1, seed=SEED)
        tag = "HELD OUT" if sym in HELD_OUT else "reference, not evidence"
        print(f"\n{'=' * 80}\n===== {sym} ({tag}) =====")
        real = walks(s, unit, COSTS[sym])
        fake = walks(shuf, atr(shuf), COSTS[sym])
        shape("real", real)
        shape("twin b=1", fake)
        if sym in HELD_OUT:
            pooled.extend(real)
            pooled_twin.extend(fake)
    print(f"\n{'=' * 80}\n===== pooled over {', '.join(HELD_OUT)} =====")
    shape("real", pooled)
    shape("twin b=1", pooled_twin)
    surface("real", pooled)
    surface("twin b=1", pooled_twin)


if __name__ == "__main__":
    main()
