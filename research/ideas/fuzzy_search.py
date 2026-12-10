"""An automated search over fuzzy candle *sequences*, gated on a second instrument.

Everything in [`fuzzy-candles.md`](../docs/fuzzy-candles.md) and
[`pin-bars.md`](../docs/pin-bars.md) tested **one bar's** grade. That is the
gap this file exists for, and it is a real one: the classical candle patterns
are multi-bar - engulfing, inside bars, morning star, three soldiers - and a
single-bar encoding cannot express any of them. A two-bar sequence of coarse
grades is 225 labels and a three-bar sequence is 3,375, and neither has been
looked at.

The second untested thing is the horizon at **4h**, where the round trip is
**0.006 ATR** against 0.033 at 15m and 0.062 at 5m. Only h=1 and h=4 were run
there. An effect of 0.03 ATR is worthless at 5m and pays five times its cost
at 4h, so the long horizons on the slow clock are where an effect of the size
already measured would actually show up.

## The design decision that matters: the gate is inside the loop

A 3,375-label search at `|t| > 2` will emit about 150 significant labels from a
series with nothing in it. The earlier search handled that with a block-1 twin,
an arithmetic null and an in-sample-to-out-of-sample carry, and **all three
were satisfied by a pin bar that then read -0.0246 on instruments it had not
been found on**. The control that worked was a different instrument.

So here it is not a follow-up, it is a **gate**. Nothing is reported until it
has already survived confirmation on instruments the search never looked at.
The loop is:

1. **Discover** on EURUSD only. Keep labels with at least `MIN_N` samples and
   `|t| > T_DISCOVER` - deliberately 3, not 2, because the point of a wide
   search is that the usual bar is too low for it.
2. **Take the direction from the discovery sign.** A sequence label carries no
   inherent direction, so this is a fit, and it is the thing the confirmation
   set has to pay for.
3. **Confirm** on the other instruments, pooled: the same label, the same
   direction, positive net R after each instrument's own cost, `t >= 2`.
4. **Control** with a block-1 twin on the discovery instrument. Whole bars
   shuffled singly, so a sequence of bar shapes is as real as the market's and
   no adjacent pair survives - which is the only valid null for a forward
   return (`a-block-shuffle-needs-blocks-no-longer-than-the-horizon`).
5. Report the count that reaches each stage, so the attrition is visible. A
   search that discovers 150 and confirms 3 has told you about the 150.

## What would count

A label that clears every stage is still only a candidate - it was selected on
EURUSD and its direction was fitted there - but it would be the first thing in
this line to survive the test that killed the last one, and it would deserve
its own pre-registered run on a fourth instrument and a held-out period.

The honest prior remains `direction-is-closed-not-just-null`, and four
independent arms of this line have now landed on "the information is real and
the size of the spread". The reason to run this anyway is that none of them
looked at a sequence, and the slow clock makes spread-sized effects tradable.
"""

from __future__ import annotations

import datetime as dt
import sys
import warnings
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

warnings.filterwarnings("ignore")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from five_theories import atr, twin  # noqa: E402
from nautilus_trader.indicators.fuzzy_candlesticks import FuzzyCandlesticks  # noqa: E402
from pin_bars import PERIOD, THRESHOLDS, load_csv  # noqa: E402

#: Sequence lengths. One bar is covered by fuzzy_shapes.py and is not repeated.
LENGTHS = (2, 3)
#: Bars held. The long ones matter at 4h, where cost is 0.006 ATR.
HORIZONS = (4, 12, 48)
#: Samples a label needs on the discovery instrument.
MIN_N = 100
#: The discovery bar, set at 3 rather than 2 because the search is wide.
T_DISCOVER = 3.0
#: The confirmation bar, pooled over the other instruments.
T_CONFIRM = 2.0
SEED = 20261210
#: Bars a year below which a series is a daily series wearing an intraday
#: label. `the-oldest-bar-is-not-where-the-data-starts`: EURUSD H4 carries
#: about 258 bars a year before 1999 and 1,600 after, and the live terminal
#: reports the same 1971 bar at the same price on six different clocks. The
#: cut is found per instrument rather than fixed, because GBPUSD and USDJPY
#: start in different years.
DENSE_PER_YEAR = {"4h": 1200, "15m": 10000}

#: Live relative spreads, per symbol, off each one's own point size.
COSTS = {
    "EURUSD": 1.858e-05,
    "GBPUSD": 2.324e-05,
    "USDJPY": 1.856e-05,
    "XAUUSD": 4.051e-05,
}
BOOK = {
    "4h": (Path(".secrets/broker"), "{sym}_4h_broker.csv.gz"),
    "15m": (Path(".secrets/broker-fine"), "{sym}_15m_broker.csv.gz"),
}
DISCOVER = "EURUSD"
CONFIRM = ("GBPUSD", "USDJPY", "XAUUSD")


def dense_from(s, clock: str):
    """Trim the leading stretch where the series is really a daily one.

    The floor is the lower of a fixed count and half the busiest year's, so a
    partial year at the start or end of a file is not mistaken for a sparse
    one. The fixed figure alone threw away 7,000 good 15m bars because that
    file happens to begin in September.
    """
    years = Counter(dt.datetime.fromtimestamp(int(t) / 1e9, dt.UTC).year for t in s.ts)
    if not years:
        return s, None
    floor = min(DENSE_PER_YEAR[clock], max(years.values()) // 2)
    good = sorted(y for y, n in years.items() if n >= floor)
    if not good:
        return s, None
    cut = dt.datetime(good[0], 1, 1, tzinfo=dt.UTC).timestamp() * 1e9
    keep = s.ts >= cut
    from five_theories import Series

    return (
        Series(
            ts=s.ts[keep],
            open=s.open[keep],
            high=s.high[keep],
            low=s.low[keep],
            close=s.close[keep],
        ),
        good[0],
    )


def grades(s) -> np.ndarray:
    """One coarse grade per bar: direction and body, as a small integer."""
    ind = FuzzyCandlesticks(PERIOD, *THRESHOLDS)
    n = len(s.close)
    out = np.full(n, -1)
    for i in range(n):
        ind.update_raw(float(s.open[i]), float(s.high[i]), float(s.low[i]), float(s.close[i]))
        if not ind.initialized:
            continue
        vec = ind.vector
        # direction is -1, 0 or 1; body is 0 to 4. 15 combinations.
        out[i] = (int(vec[0]) + 1) * 5 + int(vec[2])
    return out


def pots(
    s, unit: np.ndarray, grade: np.ndarray, length: int, horizon: int, cost_rel: float
) -> dict[tuple, list[tuple[float, float]]]:
    """Forward move and cost, bucketed by the last `length` grades.

    **Non-overlap is enforced per label, not globally, and that is the
    difference between testing this and not testing it.** The first version
    strode the whole series by `horizon`, which at h=48 discards 47 of every 48
    bars: a 3,375-label space then received about three samples a label, **no
    label reached the hundred-sample floor, and the run printed zeros** - a
    failure to test that reads exactly like a null.

    Each label keeps its own cursor instead, so its events are spaced at least
    `horizon` apart and the statistic computed for that label is on a
    non-overlapping sample. That is what `overlapping-outcome-windows-leak`
    requires, since the t is per label. Two *different* labels may overlap in
    time, which costs nothing because no statistic is computed across them.
    """
    n = len(s.close)
    out: dict[tuple, list[tuple[float, float]]] = defaultdict(list)
    free: dict[tuple, int] = {}
    for i in range(PERIOD + length + 1, n - horizon - 2):
        window = grade[i - length + 1 : i + 1]
        if window.min() < 0 or not np.isfinite(unit[i]) or unit[i] <= 0:
            continue
        label = tuple(int(x) for x in window)
        if i < free.get(label, 0):
            continue
        entry = float(s.open[i + 1])
        leave = float(s.open[i + 1 + horizon])
        out[label].append(
            (
                (leave - entry) / float(unit[i]),
                cost_rel / (float(unit[i]) / float(s.close[i])),
            )
        )
        free[label] = i + horizon
    return out


def stat(rows: list[tuple[float, float]], side: float = 0.0):
    """n, mean signed net R and its t. `side` 0 means report the raw sign."""
    moves = np.array([a for a, _b in rows])
    costs = np.array([b for _a, b in rows])
    if len(moves) < 2:
        return (len(moves), float("nan"), float("nan"))
    if side == 0.0:
        net = moves
    else:
        net = side * moves - costs
    mean = float(np.mean(net))
    se = float(np.std(net, ddof=1) / np.sqrt(len(net)))
    return (len(net), mean, mean / se if se > 0 else 0.0)


def name_of(label: tuple) -> str:
    out = []
    for g in label:
        d, b = divmod(int(g), 5)
        out.append(f"{['bear', 'flat', 'bull'][d]}{b}")
    return "-".join(out)


def main() -> None:
    print(
        "\n##### a search over fuzzy candle sequences, gated on other instruments #####\n"
        f"discover on {DISCOVER} at |t| > {T_DISCOVER} and n >= {MIN_N}; take the\n"
        f"direction from the discovery sign; then require positive net R at\n"
        f"t >= {T_CONFIRM} pooled over {', '.join(CONFIRM)}, each at its own cost.\n"
        "nothing is reported that has not already passed that gate.\n"
    )
    for clock in ("4h", "15m"):
        folder, pattern = BOOK[clock]
        loaded = {}
        for sym in (DISCOVER, *CONFIRM):
            path = folder / pattern.format(sym=sym.lower())
            if not path.exists():
                continue
            raw = load_csv(path)
            s, year = dense_from(raw, clock)
            loaded[sym] = s
            print(
                f"  {clock:4s} {sym:8s} {len(raw.close):>7,d} bars -> "
                f"{len(s.close):>7,d} from {year}"
            )
        if DISCOVER not in loaded:
            continue
        disc = loaded[DISCOVER]
        unit_d = atr(disc)
        grade_d = grades(disc)
        shuf = twin(disc, block=1, seed=SEED)
        grade_t = grades(shuf)
        unit_t = atr(shuf)
        others = {sym: (s, atr(s), grades(s)) for sym, s in loaded.items() if sym != DISCOVER}

        for length in LENGTHS:
            for horizon in HORIZONS:
                found = pots(disc, unit_d, grade_d, length, horizon, COSTS[DISCOVER])
                fake = pots(shuf, unit_t, grade_t, length, horizon, COSTS[DISCOVER])
                tested = {k: v for k, v in found.items() if len(v) >= MIN_N}
                picks = []
                for label, rows in tested.items():
                    n, mean, t = stat(rows)
                    if abs(t) < T_DISCOVER:
                        continue
                    side = 1.0 if mean > 0 else -1.0
                    _n2, net, _t2 = stat(rows, side)
                    if net <= 0:
                        continue
                    picks.append((label, side, n, net, t))
                twin_hits = sum(
                    1 for v in fake.values() if len(v) >= MIN_N and abs(stat(v)[2]) >= T_DISCOVER
                )
                survivors = []
                for label, side, n, net, t in picks:
                    pooled: list[tuple[float, float]] = []
                    for _sym, (s2, u2, g2) in others.items():
                        got = pots(s2, u2, g2, length, horizon, COSTS[_sym])
                        pooled.extend(got.get(label, []))
                    if len(pooled) < MIN_N:
                        continue
                    n2, net2, t2 = stat(pooled, side)
                    if net2 > 0 and t2 >= T_CONFIRM:
                        survivors.append((label, side, n, net, t, n2, net2, t2))
                print(
                    f"\n  {clock}, {length}-bar sequences, h={horizon}: "
                    f"{len(tested)} labels tested, {len(picks)} discovered "
                    f"(twin {twin_hits}), {len(survivors)} confirmed"
                )
                if survivors:
                    print(
                        f"    {'sequence':22s}{'side':>6s}{'n':>7s}{'net R':>9s}"
                        f"{'t':>7s} | {'conf n':>8s}{'conf R':>9s}{'conf t':>8s}"
                    )
                    for label, side, n, net, t, n2, net2, t2 in sorted(
                        survivors, key=lambda r: -r[7]
                    ):
                        print(
                            f"    {name_of(label):22s}{side:>+6.0f}{n:>7d}{net:>+9.4f}"
                            f"{t:>7.1f} | {n2:>8d}{net2:>+9.4f}{t2:>8.1f}"
                        )


if __name__ == "__main__":
    main()
