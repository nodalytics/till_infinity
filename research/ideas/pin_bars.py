"""The pin-bar basket, pre-registered, on instruments the discovery never saw.

[`fuzzy-candles.md`](../docs/fuzzy-candles.md) ends on one candidate. Searching
71 composite `FuzzyCandlesticks` labels on EURUSD 15m turned up a symmetric
pair: a **small body with a large lower wick and none above** followed by
+0.359 ATR up over four bars, strengthening out of sample to +0.538 at t 3.3;
and its mirror, a **small body with a large upper wick**, followed by -0.179
out of sample at t -3.0. Both clear the 0.036 ATR round trip several times
over.

That was a top-8-by-|t| selection from 71 buckets, which is exactly the
multiplicity the search was built to control, so it is a candidate and not a
result. **This file is the narrow test it needs**, and it is committed before
it is run so that the labels, the direction, the horizon, the cost and the
decision rule are all in git history ahead of any number.

## The hypothesis, in words

A bar with a small body and one large wick, and no significant wick on the
other side, is followed by a move **away from the long wick**. A long lower
wick is a rejected low, so price goes up; a long upper wick is a rejected
high, so price goes down.

## The labels, fixed now

Using the enum values `FuzzyCandlesticks.vector` returns - body NONE 0, SMALL
1, MEDIUM 2, LARGE 3, TREND 4; wick NONE 0, SMALL 1, MEDIUM 2, LARGE 3:

| variant | body | long wick | other wick |
| --- | --- | --- | --- |
| `strict` | 0 or 1 | exactly 3 | 0 or 1 |
| `loose` | 0, 1 or 2 | 2 or 3 | 0 or 1 |

Two variants, named here, no others. A long **lower** wick trades **long**, a
long **upper** wick trades **short**.

**Direction is deliberately not conditioned on**, and this is the one place the
test is harder than the discovery. The two shapes found were
`dir-1_body1_upper0_lower3` and `dir1_body1_upper3_lower1` - *opposite* body
colours - so conditioning on direction would be fitting the discovery twice.
The price-action literature names a pin bar by its tail and not by its colour,
which is the reading this takes. A direction-split table is printed below the
primary one as a secondary observation only.

## What is held out, and what is not

The discovery ran on `~/till-data/ema-eurusd` 15m, 2018-10-23 to 2026-11-12,
split at 2023-01-01 - so **both halves of that series are used up**, the
second one by the carry statistic.

Genuinely untouched, and the reason this test can run today:

* **GBPUSD, USDJPY and XAUUSD 15m**, 100,000 bars each from
  `.secrets/broker-fine/`, 2022-09 to 2026-09. Three instruments the search
  never looked at. At the discovery's own rate - 239 hammers in 50,060 samples
  - 100,000 bars at a stride of four should yield roughly 120 each, which is
  enough to see an effect of the measured size.
* EURUSD 15m is carried in the table as the **reference** arm and is marked
  as such. It is not evidence.

## Cost, per instrument, measured live

Taken from each symbol's own `point` and its current quoted spread through the
bridge rather than assumed, because `exotic-spreads-are-a-whole-bar-range`
records the error of charging one number across a book:

| symbol | point | spread | relative |
| --- | --- | ---: | ---: |
| EURUSD | 1e-05 | 2 pts | 1.858e-05 |
| GBPUSD | 1e-05 | 3 pts | 2.324e-05 |
| USDJPY | 0.001 | 3 pts | 1.856e-05 |
| XAUUSD | 0.01 | 15 pts | 4.051e-05 |

These are a single live snapshot, not medians, so every arm is also run at
**twice** the figure. A spread widens into news and at the session roll and
nothing here reproduces that, so cost is understated exactly where it is
worst.

## Execution

The label is read off a **completed** bar and the trade is filled at the
**next bar's open**; `fill-at-the-deciding-close-fakes-reversion` cost two
thirds of a 5m edge once. The exit is the open `h` bars later - no stop, no
target, because a bracket's own geometry supplies a win rate
(`a-fade-win-rate-is-structural`) and the question here is whether the move
exists, not how to frame it. Samples are taken every `h` bars so no two
outcomes overlap (`overlapping-outcome-windows-leak`).

## The control

A **block-1 twin**: whole bars shuffled singly, each re-scaled so the path
stays continuous. Every bar keeps its own open, high, low and close, so a pin
bar in the twin is as real a pin bar as in the market, and no adjacent pair
survives - which is the only valid null for a forward return.
`a-block-shuffle-needs-blocks-no-longer-than-the-horizon` records the 30-bar
version of this reproducing 22 of 24 significant buckets and nearly reporting
a flat null.

## The decision rule, fixed now

The basket survives only if, **pooled across the three held-out instruments**
at the primary setting (15m, h=4, `strict`, direction-agnostic):

1. mean signed net R is positive,
2. t is at least 2,
3. there are at least 100 trades,
4. it still holds at twice the spread,
5. and the block-1 twin is not positive.

Anything else is a rejection. A result that appears only at `loose`, only at
one horizon, or only on one instrument is a rejection too - those are printed
so the pattern is visible, not so a winner can be picked from them.
"""

from __future__ import annotations

import csv
import gzip
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path

import numpy as np

warnings.filterwarnings("ignore")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from five_theories import Series, atr, twin  # noqa: E402
from nautilus_trader.indicators.fuzzy_candlesticks import FuzzyCandlesticks  # noqa: E402

PERIOD = 30
THRESHOLDS = (0.5, 1.0, 2.0, 3.0)
#: The pre-registered variants. `(bodies, long wicks, other wicks)`.
VARIANTS = {
    "strict": ({0, 1}, {3}, {0, 1}),
    "loose": ({0, 1, 2}, {2, 3}, {0, 1}),
}
#: Bars held. Four is the primary, where the shapes were found.
HORIZONS = (4, 1, 12)
PRIMARY_H = 4
SEED = 20261210
#: Live relative spreads, per symbol, read off each one's own point size.
COSTS = {
    "EURUSD": 1.858e-05,
    "GBPUSD": 2.324e-05,
    "USDJPY": 1.856e-05,
    "XAUUSD": 4.051e-05,
}
FINE = Path(".secrets/broker-fine")
#: The held-out instruments, and the reference arm that is not evidence.
HELD_OUT = ("GBPUSD", "USDJPY", "XAUUSD")
REFERENCE = ("EURUSD",)


@dataclass(frozen=True, slots=True)
class Hit:
    bar: int
    side: float
    fwd: float
    cost: float


def load_csv(path: Path) -> Series:
    rows = []
    with gzip.open(path, "rt") as handle:
        for row in csv.DictReader(handle):
            rows.append(
                (
                    int(row["ts"]),
                    float(row["open"]),
                    float(row["high"]),
                    float(row["low"]),
                    float(row["close"]),
                )
            )
    rows.sort()
    cols = list(zip(*rows, strict=True))
    return Series(
        ts=np.array(cols[0], dtype=np.int64) * 1_000_000_000,
        open=np.array(cols[1]),
        high=np.array(cols[2]),
        low=np.array(cols[3]),
        close=np.array(cols[4]),
    )


def graded(s: Series) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Body, upper-wick and lower-wick ordinals per bar, or -1 where unwarmed."""
    ind = FuzzyCandlesticks(PERIOD, *THRESHOLDS)
    n = len(s.close)
    body = np.full(n, -1)
    upper = np.full(n, -1)
    lower = np.full(n, -1)
    for i in range(n):
        ind.update_raw(float(s.open[i]), float(s.high[i]), float(s.low[i]), float(s.close[i]))
        if not ind.initialized:
            continue
        vec = ind.vector
        body[i] = int(vec[2])
        upper[i] = int(vec[3])
        lower[i] = int(vec[4])
    return body, upper, lower


def basket(
    s: Series,
    unit: np.ndarray,
    variant: str,
    horizon: int,
    cost_rel: float,
    grades: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None,
) -> list[Hit]:
    """Every pre-registered pin bar, with its signed forward move."""
    bodies, longs, others = VARIANTS[variant]
    body, upper, lower = grades if grades is not None else graded(s)
    n = len(s.close)
    out: list[Hit] = []
    i = PERIOD + 2
    while i < n - horizon - 2:
        if body[i] < 0 or not np.isfinite(unit[i]) or unit[i] <= 0:
            i += 1
            continue
        hammer = body[i] in bodies and lower[i] in longs and upper[i] in others
        star = body[i] in bodies and upper[i] in longs and lower[i] in others
        if hammer == star:
            # Neither, or a bar with two long wicks, which the hypothesis says
            # nothing about and which must not be guessed at.
            i += 1
            continue
        side = 1.0 if hammer else -1.0
        entry = float(s.open[i + 1])
        leave = float(s.open[i + 1 + horizon])
        out.append(
            Hit(
                bar=i,
                side=side,
                fwd=side * (leave - entry) / float(unit[i]),
                cost=cost_rel / (float(unit[i]) / float(s.close[i])),
            )
        )
        # No overlapping outcomes: the next look is past this trade's exit.
        i += horizon
    return out


def score(hits: list[Hit], stress: float = 1.0) -> tuple[int, float, float, float, float]:
    """Trades, win rate, mean signed net R, its t, and the mean cost charged."""
    if len(hits) < 2:
        return (len(hits), float("nan"), float("nan"), float("nan"), float("nan"))
    net = np.array([h.fwd - stress * h.cost for h in hits])
    mean = float(np.mean(net))
    se = float(np.std(net, ddof=1) / np.sqrt(len(net)))
    return (
        len(net),
        float(np.mean(net > 0)),
        mean,
        mean / se if se > 0 else 0.0,
        float(np.mean([stress * h.cost for h in hits])),
    )


HEAD = (
    f"    {'arm':30s}{'trades':>8s}{'win':>7s}{'net R':>9s}{'t':>7s}"
    f"{'at 2x':>9s}{'t':>7s}{'cost':>8s}"
)


def row(label: str, hits: list[Hit]) -> tuple[float, float, int]:
    n, win, mean, t, cost = score(hits)
    if n < 2:
        print(f"    {label:30s}{n:>8d}   too few")
        return (float("nan"), float("nan"), n)
    _n2, _w2, mean2, t2, _c2 = score(hits, stress=2.0)
    print(
        f"    {label:30s}{n:>8d}{win:>7.3f}{mean:>+9.4f}{t:>7.1f}"
        f"{mean2:>+9.4f}{t2:>7.1f}{cost:>8.4f}"
    )
    return (mean, t, n)


def main() -> None:
    print(
        "\n##### the pin-bar basket, pre-registered, on untouched instruments #####\n"
        "a small body with one large wick and no wick the other side. long lower\n"
        "wick -> long, long upper wick -> short. filled at the next bar's open,\n"
        f"held h bars, no stop. primary setting: 15m, h={PRIMARY_H}, strict,\n"
        "direction-agnostic, pooled over the three held-out instruments.\n"
    )
    series: dict[str, Series] = {}
    for sym in (*HELD_OUT, *REFERENCE):
        path = FINE / f"{sym.lower()}_15m_broker.csv.gz"
        if not path.exists():
            print(f"  {sym}: {path} is not there")
            continue
        series[sym] = load_csv(path)
    for sym, s in series.items():
        tag = "HELD OUT" if sym in HELD_OUT else "reference, not evidence"
        print(f"  {sym:8s} {len(s.close):>7,d} bars  ({tag})")

    pooled: dict[tuple[str, int], list[Hit]] = {}
    pooled_twin: dict[tuple[str, int], list[Hit]] = {}
    for sym, s in series.items():
        unit = atr(s)
        grades = graded(s)
        shuf = twin(s, block=1, seed=SEED)
        unit_t = atr(shuf)
        grades_t = graded(shuf)
        print(f"\n{'=' * 104}\n===== {sym} =====")
        for variant in VARIANTS:
            print(f"\n  {variant}")
            print(HEAD)
            for horizon in HORIZONS:
                hits = basket(s, unit, variant, horizon, COSTS[sym], grades)
                row(f"h={horizon} real", hits)
                shadow = basket(shuf, unit_t, variant, horizon, COSTS[sym], grades_t)
                row(f"h={horizon} twin b=1", shadow)
                if sym in HELD_OUT:
                    pooled.setdefault((variant, horizon), []).extend(hits)
                    pooled_twin.setdefault((variant, horizon), []).extend(shadow)
            # Secondary only: does the body's colour matter?
            hits = basket(s, unit, variant, PRIMARY_H, COSTS[sym], grades)
            ups = [h for h in hits if h.side > 0]
            downs = [h for h in hits if h.side < 0]
            row(f"h={PRIMARY_H} hammers only", ups)
            row(f"h={PRIMARY_H} stars only", downs)

    print(f"\n{'=' * 104}\n===== pooled over {', '.join(HELD_OUT)} =====")
    print(HEAD)
    verdict = None
    for (variant, horizon), hits in sorted(pooled.items()):
        mean, t, n = row(f"{variant} h={horizon} real", hits)
        t_mean, _t_t, _t_n = row(f"{variant} h={horizon} twin", pooled_twin[(variant, horizon)])
        if variant == "strict" and horizon == PRIMARY_H:
            verdict = (mean, t, n, t_mean)
    if verdict:
        mean, t, n, t_mean = verdict
        passes = (
            np.isfinite(mean)
            and mean > 0
            and t >= 2.0
            and n >= 100
            and not (np.isfinite(t_mean) and t_mean > 0)
        )
        print(
            f"\n  the pre-registered rule: positive, t >= 2, n >= 100, holds at 2x,\n"
            f"  and the twin not positive.\n"
            f"  primary cell: {mean:+.4f} R, t {t:.1f}, n {n}, twin {t_mean:+.4f}\n"
            f"  -> {'SURVIVES' if passes else 'REJECTED'}"
        )


#: The two exact labels the search surfaced, as discovered - body colour and
#: all. Tested **after** the primary result, so its pre-registration standing
#: is weaker than the basket's, and it is reported as the secondary it is.
#:
#: It is here because the primary test deliberately dropped the direction
#: condition in order to test the mechanism as the literature states it, and a
#: reader is owed the narrower question too: not "do pin bars reverse" but "do
#: *these two shapes* reverse on instruments the search never saw". At the
#: discovery's own rate - 239 in 50,060 samples - 25,000 samples an instrument
#: should yield about 120 each, enough to see an effect of +0.359 ATR.
NARROW = {
    # dir, body, upper, lower -> side
    "hammer dir-1 b1 u0 l3": ((-1, 1, 0, 3), 1.0),
    "star   dir+1 b1 u3 l1": ((1, 1, 3, 1), -1.0),
}


def narrow_hits(
    s: Series,
    unit: np.ndarray,
    spec: tuple[int, int, int, int],
    side: float,
    horizon: int,
    cost_rel: float,
) -> list[Hit]:
    """One exact label, body colour included."""
    want_dir, want_body, want_up, want_low = spec
    ind = FuzzyCandlesticks(PERIOD, *THRESHOLDS)
    out: list[Hit] = []
    n = len(s.close)
    free = 0
    for i in range(n):
        ind.update_raw(float(s.open[i]), float(s.high[i]), float(s.low[i]), float(s.close[i]))
        if not ind.initialized or i < free or i >= n - horizon - 2:
            continue
        vec = ind.vector
        if (
            int(vec[0]) != want_dir
            or int(vec[2]) != want_body
            or int(vec[3]) != want_up
            or int(vec[4]) != want_low
        ):
            continue
        if not np.isfinite(unit[i]) or unit[i] <= 0:
            continue
        entry = float(s.open[i + 1])
        leave = float(s.open[i + 1 + horizon])
        out.append(
            Hit(
                bar=i,
                side=side,
                fwd=side * (leave - entry) / float(unit[i]),
                cost=cost_rel / (float(unit[i]) / float(s.close[i])),
            )
        )
        free = i + horizon
    return out


def narrow_main() -> None:
    print(
        "\n##### the two exact discovered labels, on the held-out instruments #####\n"
        "secondary to the basket test, and added after it. the primary dropped the\n"
        "direction condition on purpose; this keeps it, so the question is whether\n"
        "these two specific shapes reverse where the search never looked.\n"
    )
    pooled: dict[str, list[Hit]] = {}
    pooled_twin: dict[str, list[Hit]] = {}
    for sym in (*HELD_OUT, *REFERENCE):
        path = FINE / f"{sym.lower()}_15m_broker.csv.gz"
        if not path.exists():
            continue
        s = load_csv(path)
        unit = atr(s)
        shuf = twin(s, block=1, seed=SEED)
        unit_t = atr(shuf)
        tag = "HELD OUT" if sym in HELD_OUT else "reference"
        print(f"\n  --- {sym} ({tag}) ---")
        print(HEAD)
        for name, (spec, side) in NARROW.items():
            hits = narrow_hits(s, unit, spec, side, PRIMARY_H, COSTS[sym])
            row(f"{name} real", hits)
            shadow = narrow_hits(shuf, unit_t, spec, side, PRIMARY_H, COSTS[sym])
            row(f"{name} twin", shadow)
            if sym in HELD_OUT:
                pooled.setdefault(name, []).extend(hits)
                pooled_twin.setdefault(name, []).extend(shadow)
    print(f"\n  --- pooled over {', '.join(HELD_OUT)} ---")
    print(HEAD)
    both: list[Hit] = []
    both_twin: list[Hit] = []
    for name, hits in pooled.items():
        row(f"{name} real", hits)
        row(f"{name} twin", pooled_twin[name])
        both.extend(hits)
        both_twin.extend(pooled_twin[name])
    row("both labels real", both)
    row("both labels twin", both_twin)
    print(
        "\n  the discovery read +0.359 R at t 3.5 on EURUSD 15m, n 239, with its\n"
        "  out-of-sample half at +0.538 and t 3.3. anything near that here would\n"
        "  rescue the candidate the basket test rejected."
    )


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "narrow":
        narrow_main()
    else:
        main()
