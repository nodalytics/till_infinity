"""Three level definitions, one touch-outcome framework, and the controls.

The question is whether a price level that has been reached before behaves
differently the next time it is reached. Three sources of levels are under
test, from two papers and from the desk's own idea, and the framework is
deliberately shared so that the numbers are comparable:

**round** - Osler, *Currency Orders and Exchange Rate Dynamics* (FRBNY Staff
Report 125, 2001), on the complete conditional order book of one FX dealing
bank, 1999-09-01 to 2000-04-11, 9,667 orders of which 33% were euro-dollar.
Take-profit orders cluster **at** round numbers and reverse price; stop-loss
orders cluster **just beyond** them and intensify a move. So round numbers
should be partially reflecting barriers, and a move that crosses one should
accelerate. Osler's own measured numbers on actual rates are a bounce
frequency **4.6 percentage points** higher at round numbers, and a post-break
move **0.0014% larger** against a base of 0.0063% at 30 minutes. Her level
grid is quotes ending in 00 and 50 of a four-decimal quote - multiples of
0.0050 on EURUSD - and a "hit" is price coming within **0.01%** of the level.

**swing** - Chung and Bellotti, arXiv 2101.07410, on 2018 one-minute EURUSD,
LLOY and Brent. A level is the rolling window's min or max, widened to a zone
of half-width gamma, where gamma is the mean absolute one-bar price change.
Discovery freezes while price is inside the zone. The claim is that the bounce
probability **rises with the number of prior bounces**, and decays with time
since the last one.

**origin** - the desk's own: where price *transitioned* from one area to
another, which is a displacement candle, marked back to the last candle that
opposed it. Fresh means price has not returned yet.

## What is shared, and why that is the point

One touch-outcome definition for all three, which is Chung and Bellotti's:
price enters the zone from one side; a **bounce** leaves the same side without
the far edge being reached, a **break** leaves through the far edge. Prior
tests are counted per level. Without a shared definition, "round numbers bounce
more" and "a tested level bounces more" are measured on different events and
cannot be put beside each other.

## Three controls, because each closes a different hole

1. **A shuffled market.** The same code on a catalogue of shuffled returns -
   same distribution, no order. This is Chung and Bellotti's own control and
   it is the one that decides: `permutation-significance-needs-a-structural-
   control` records a p of 0.000 against a circular-shift null on a finding a
   shuffled market reproduced exactly.
2. **A placebo level at a matched distance.** The hole in Chung and Bellotti,
   who have no random-level arm. This desk has `a-return-rate-is-geometry`
   recorded from a distance-matched placebo matching a return rate outright,
   so a level claim without one is not a claim. Osler has this control - her
   "arbitrary numbers" - and it is reproduced here as the off-grid midpoint.
3. **A P&L, not a probability.** `the-origin-picks-a-distance-not-a-
   probability`: a bounce rate is not an edge until a stop and a target turn it
   into one, and `a-fade-win-rate-is-structural` puts the breakeven rate for a
   1:2 fade at 0.59 to 0.65. A +4.6 point bounce rate from a base near 0.5 does
   not reach it. The fade is priced here so that the gap is a number rather
   than an argument.

Gamma is computed on an **expanding** window. Chung and Bellotti's equation 1
averages over the whole series, which is not available at the bar it is used
on; the full-sample version is kept as an arm so the size of that look-ahead
is visible rather than assumed small.
"""

from __future__ import annotations

import math
import warnings
from collections import defaultdict

import os

import numpy as np

warnings.filterwarnings("ignore")

from nautilus_trader.persistence.catalog import ParquetDataCatalog  # noqa: E402

#: The catalogue, the twin and the cost are overridable from the environment
#: so that the same committed script can be re-run on a deeper pull without
#: its defaults moving. `TILL_COST` matters more than it looks: at five
#: decimals a EURUSD spread quantises to 2e-05 absolute, so the *relative*
#: figure read off a catalogue depends on the price level its series happens
#: to span - 1.63e-05 on the 1999-2026 pull against 1.756e-05 on the 2018-2026
#: one, for the same cost in price terms. Pin it to compare the two.
#: `TILL_CLOCKS` is a comma-separated subset of the clock labels.
CATALOGUE = os.environ.get("TILL_CATALOGUE", "/home/ose/till-data/ema-eurusd")
SHUFFLED = os.environ.get("TILL_SHUFFLED", "/home/ose/till-data/ema-eurusd-shuffled")

ATR_SPAN = 14
#: Osler's round-number grid on a four-decimal quote: rates ending in 00 or 50.
ROUND_STEP = 0.0050
#: Osler's hit tolerance, as a fraction of price.
HIT_FRACTION = 0.0001
#: Chung and Bellotti's rolling window, in bars. 60 and 240 minutes on their
#: one-minute data; here, the same counts on each clock, which is the sweep.
SWING_WINDOW = 60
#: A displacement candle, as a multiple of ATR. The value `origin_path.py` used.
IMPULSE_BODY = 1.5
#: How long a touch has to resolve before it is dropped, in bars. A touch that
#: never resolves is not a bounce and not a break, and counting it as either
#: would be the choice doing the work.
PATIENCE = 48
#: The fade's geometry, in ATR. Stop one, target two, so the breakeven win rate
#: is structural and known before any arm is run.
STOP_ATR = 1.0
TARGET_ATR = 2.0
#: The target sweep, in ATR, at the same one-ATR stop. `the-origin-picks-a-
#: distance-not-a-probability` is the note that a return *rate* says nothing
#: until a distance is named, so a bounce rate that does not pay at 2:1 has to
#: be asked whether it pays at any reward-to-risk before it is called dead.
#: The breakeven win rate is `1 / (1 + target)`, which is known before the run:
#: 0.667 at 0.5, 0.571 at 0.75, 0.500 at 1.0, 0.400 at 1.5, 0.333 at 2.0.
TARGETS = (0.5, 0.75, 1.0, 1.5, 2.0)


def ema(values: np.ndarray, span: int) -> np.ndarray:
    alpha = 2.0 / (span + 1.0)
    out = np.empty_like(values)
    out[0] = values[0]
    for i in range(1, len(values)):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def true_range(high, low, close):
    prev = np.concatenate([[close[0]], close[:-1]])
    return np.maximum(high - low, np.maximum(np.abs(high - prev), np.abs(low - prev)))


def score(net: np.ndarray) -> tuple:
    wins, losses = net[net > 0], net[net <= 0]
    mw = wins.mean() if len(wins) else 0.0
    ml = -losses.mean() if len(losses) else 0.0
    needs = ml / (mw + ml) if (mw + ml) > 0 else float("nan")
    se = net.std(ddof=1) / math.sqrt(len(net)) if len(net) > 1 else float("nan")
    return (net > 0).mean(), needs, net.mean(), se, net.mean() / se if se > 0 else 0.0


def posterior(hits: int, total: int) -> tuple[float, float]:
    """Chung and Bellotti's estimator: a uniform prior and a binomial likelihood.

    Beta(n+1, N-n+1), so the mean is (n+1)/(N+2) and never 0 or 1 on a thin
    cell. Returned with one standard deviation, which is the interval the paper
    plots.
    """
    mean = (hits + 1) / (total + 2)
    var = (hits + 1) * (total - hits + 1) / ((total + 3) * (total + 2) ** 2)
    return mean, math.sqrt(var)


# ------------------------------------------------------------------- levels
#
# Each source yields, per bar, the zone that is "in play" if any, as
# `(low, high, key)`. `key` identifies the level across bars so prior tests can
# be counted; it is a grid index, a rounded price, or an origin's bar number.


def round_zones(close: np.ndarray, *, offset: float) -> dict[int, tuple[float, float, int]]:
    """The nearest grid level to each bar, as a zone of Osler's hit tolerance.

    `offset` of zero is the round grid; half a step is the arbitrary-number
    control, which sits exactly between two round numbers and is therefore
    distance-matched to it by construction.
    """
    out: dict[int, tuple[float, float, int]] = {}
    for i, price in enumerate(close):
        index = round((price - offset) / ROUND_STEP)
        level = index * ROUND_STEP + offset
        tol = price * HIT_FRACTION
        out[i] = (level - tol, level + tol, index)
    return out


def swing_zones(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    *,
    window: int,
    expanding: bool,
) -> dict[int, tuple[float, float, int]]:
    """Chung and Bellotti's detector: the rolling extreme, widened by gamma.

    Both the support and the resistance exist at every bar, and the one
    returned is whichever price is nearer - a level price has already moved
    away from is not the one it is about to test.
    """
    n = len(close)
    steps = np.abs(np.diff(close, prepend=close[0]))
    if expanding:
        gamma = np.cumsum(steps) / np.maximum(np.arange(n), 1)
    else:
        gamma = np.full(n, steps[1:].mean())
    out: dict[int, tuple[float, float, int]] = {}
    for i in range(window, n):
        lo = float(low[i - window : i].min())
        hi = float(high[i - window : i].max())
        g = float(gamma[i])
        if g <= 0:
            continue
        low_at = i - window + int(np.argmin(low[i - window : i]))
        high_at = i - window + int(np.argmax(high[i - window : i]))
        if abs(close[i] - lo) <= abs(close[i] - hi):
            near, at = lo, low_at
        else:
            near, at = hi, high_at
        # **The key is the bar that set the extreme, not the price.** Keying on
        # a rounded price was the first version and it is wrong in the one way
        # that matters here: two different extremes at a similar price collide,
        # so a level's "first test" can be the fifth test of a different level,
        # and a freshness gradient measured on it is measured on nothing. The
        # bar index is a genuine identity - the same pivot is the same level
        # for as long as the window still contains it. `origin` already keys on
        # its originating bar, so the two arms now count the same way.
        out[i] = (near - g, near + g, at)
    return out


def origin_zones(
    open_: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    atr: np.ndarray,
    *,
    merge: bool = False,
) -> dict[int, tuple[float, float, int]]:
    """Where price transitioned, as the candle it left from.

    A displacement candle - a body over `IMPULSE_BODY` ATR - marks a move out
    of an area. The zone is the last candle *before* it that went the other
    way, which is the area the move departed from. The level stays in play for
    every later bar until something else replaces it.

    **`merge` is the confound this detector has and `bjorgum.py` does not.**
    Without it, a displacement out of an area the market has been bouncing
    around for a week produces a *new* zone with its visit count reset to
    zero - so "fresh" can mean "a re-detection of a thoroughly tested area",
    and a freshness gradient measured on it would be measuring re-detection.
    `research/docs/bjorgum.md` folds overlapping same-side zones together for
    exactly this reason, and its freshness result points the other way, so the
    two have to be run both ways before either is believed.

    With `merge`, a new zone overlapping an earlier one inherits that one's
    key, so the visit count carries. Bounds still follow the newest candle -
    the area has been redrawn, not re-dated.
    """
    n = len(close)
    body = np.abs(close - open_)
    out: dict[int, tuple[float, float, int]] = {}
    seen: list[tuple[float, float, int]] = []
    live: tuple[float, float, int] | None = None
    for i in range(ATR_SPAN + 2, n):
        if atr[i] > 0 and body[i] > IMPULSE_BODY * atr[i]:
            up = close[i] > open_[i]
            base = None
            for k in range(i - 1, max(i - 8, 0) - 1, -1):
                against = (close[k] < open_[k]) if up else (close[k] > open_[k])
                if against:
                    base = k
                    break
            if base is not None:
                lo, hi = float(low[base]), float(high[base])
                key = base
                if merge:
                    for old_lo, old_hi, old_key in reversed(seen):
                        if lo <= old_hi and hi >= old_lo:
                            key = old_key
                            break
                    seen.append((lo, hi, key))
                live = (lo, hi, key)
        if live is not None:
            out[i] = live
    return out


def random_zones(
    close: np.ndarray,
    source: dict[int, tuple[float, float, int]],
    seed: int,
) -> dict[int, tuple[float, float, int]]:
    """A placebo zone: the same width, the same distance, the other direction.

    Matched on the two things that drive a return rate on their own - how wide
    the zone is and how far price has to travel to reach it - and on nothing
    else. `a-return-rate-is-geometry` is the note that those two alone
    reproduced a return rate in full.
    """
    rng = np.random.default_rng(seed)
    out: dict[int, tuple[float, float, int]] = {}
    for i, (lo, hi, key) in source.items():
        width = hi - lo
        gap = (lo + hi) / 2.0 - close[i]
        if gap == 0.0:
            # Degenerate: price is on the level, so there is no distance to
            # match. Jitter by the zone's own width rather than drop the
            # sample, which would match on distance by deleting the hard cases.
            gap = width * (1.0 if rng.random() < 0.5 else -1.0)
        # Mirrored through the current price: the same distance away, on the
        # other side. Nothing else about the real level is carried over.
        place = close[i] - gap
        out[i] = (place - width / 2.0, place + width / 2.0, -abs(key) - 1)
    return out


# ------------------------------------------------------------------ outcomes


def touches(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    atr: np.ndarray,
    cost_r: np.ndarray,
    zones: dict[int, tuple[float, float, int]],
    start: int,
) -> list[dict]:
    """Every resolved entry into a level's zone, with its outcome.

    One episode per entry: once inside, the level is not re-entered until price
    has left. `prior` counts this level's earlier resolved episodes, which is
    Chung and Bellotti's `b_prev`, and `age` is bars since the level was first
    seen.

    The fade is sized from the bar **after** the touch resolves into a
    direction, and filled at that bar's open - never at the close that decided
    it, which took two thirds of a 5m edge once.
    """
    n = len(close)
    seen: dict[int, int] = defaultdict(int)
    born: dict[int, int] = {}
    out: list[dict] = []
    i = start
    inside_until = -1
    while i < n - 2:
        zone = zones.get(i)
        if zone is None or i < inside_until:
            i += 1
            continue
        lo, hi, key = zone
        born.setdefault(key, i)
        if not (low[i] <= hi and high[i] >= lo):
            i += 1
            continue
        # Which side it came from: the previous close decides, and a previous
        # close inside the zone is no entry at all.
        prev = close[i - 1]
        if lo <= prev <= hi:
            i += 1
            continue
        from_below = prev < lo
        unit = atr[i]
        if unit <= 0 or not np.isfinite(cost_r[i]):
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

        # The fade: trade the bounce the level is supposed to give, entered the
        # bar after the zone is first touched, stop beyond it, target twice.
        side = -1.0 if from_below else 1.0
        entry = close[i]
        stop = entry - side * STOP_ATR * unit
        # Every target at once, off one walk forward. A separate pass per
        # target would be the same arithmetic run five times and would let the
        # five disagree about which bar resolved the stop.
        nets = dict.fromkeys(TARGETS, np.nan)
        live = set(TARGETS)
        for j in range(i + 1, min(i + 1 + PATIENCE, n)):
            hit_stop = low[j] <= stop if side > 0 else high[j] >= stop
            for reward in sorted(live):
                mark = entry + side * reward * unit
                hit_target = high[j] >= mark if side > 0 else low[j] <= mark
                # Both inside one bar: resolved against the trade, which is the
                # only assumption that cannot flatter it.
                if hit_stop:
                    nets[reward] = -STOP_ATR - cost_r[i]
                elif hit_target:
                    nets[reward] = reward - cost_r[i]
            live = {reward for reward in live if not np.isfinite(nets[reward])}
            if not live:
                break
        net = nets[TARGET_ATR]

        # Osler's second prediction, which needs the *break* and not the fade:
        # once a level is crossed, how far does price go in the two bars after?
        # Measured in ATR and signed with the break, so a bigger number is a
        # stronger continuation. Her figure is a move 0.0014% larger after a
        # round number than after an arbitrary one, on a base of 0.0063%.
        through = np.nan
        if not bounced and left is not None and left + 2 < n:
            through = (close[left + 2] - close[left]) / unit * (1.0 if from_below else -1.0)

        out.append(
            {
                "bar": i,
                "through": through,
                "prior": seen[key],
                "age": i - born[key],
                "bounced": bool(bounced),
                "r": net,
                **{f"r{reward}": value for reward, value in nets.items()},
                "width": (hi - lo) / unit,
                "reach": abs(entry - close[i - 1]) / unit,
            }
        )
        seen[key] += 1
        inside_until = left + 1
        i = left + 1
    return out


def frame(cat: ParquetDataCatalog, spec: str, cost_rel: float):
    bars = cat.bars(bar_types=[f"EURUSD.MT5-{spec}"])
    if not bars:
        return None
    open_ = np.array([float(b.open) for b in bars])
    high = np.array([float(b.high) for b in bars])
    low = np.array([float(b.low) for b in bars])
    close = np.array([float(b.close) for b in bars])
    atr = ema(true_range(high, low, close), ATR_SPAN)
    unit = atr / close
    cost_r = np.where(unit > 0, cost_rel / unit, np.inf)
    return open_, high, low, close, atr, cost_r


def spread_of(cat: ParquetDataCatalog) -> float:
    quotes = cat.quote_ticks(instrument_ids=["EUR/USD.MT5"])
    rel = np.array(
        [
            (float(q.ask_price) - float(q.bid_price))
            / ((float(q.ask_price) + float(q.bid_price)) / 2.0)
            for q in quotes[:20_000]
        ]
    )
    return float(np.median(rel[rel > 0]))


def line(label: str, arm: str, rows: list[dict]) -> tuple[float, int]:
    if len(rows) < 40:
        print(f"{label:16s}{arm:10s}{len(rows):>7d}   too few")
        return (float("nan"), len(rows))
    bounced = sum(1 for r in rows if r["bounced"])
    rate, sd = posterior(bounced, len(rows))
    traded = np.array([r["r"] for r in rows if np.isfinite(r["r"])])
    if len(traded) >= 40:
        win, needs, mean, se, t = score(traded)
        tail = f"{len(traded):>7d}{win:>8.3f}{needs:>8.3f}{mean:>+9.3f}{se:>7.3f}{t:>6.1f}"
    else:
        tail = f"{len(traded):>7d}   too few traded"
    print(f"{label:16s}{arm:10s}{len(rows):>7d}{rate:>8.3f}{sd:>7.3f}  {tail}")
    return (rate, len(rows))


def gradient(label: str, field: str, arms: dict[str, list[dict]], edges) -> None:
    """One bounce rate per bucket, real beside shuffled.

    **The shuffled column is the whole point of this function.** A fresh zone
    is reached from further away than a zone price has already been bouncing
    around in, and a longer approach makes "leave the same side within 48 bars"
    easier on its own - which `a-return-rate-is-geometry` records a
    distance-matched placebo reproducing in full. A gradient the shuffled
    market also shows is the geometry of the detector; one only the real market
    shows is the market.
    """
    print(f"  {label}: p(bounce) by {field}, and what the fade earns in that bucket")
    print(
        f"    {'bucket':>12s}{'n real':>9s}{'real':>8s}{'sd':>7s}"
        f"{'n shuf':>9s}{'shuf':>8s}{'sd':>7s}{'gap':>8s}"
        f"{'win':>8s}{'needs':>8s}{'mean R':>9s}{'t':>7s}"
    )
    for lo, hi in edges:
        cells = {}
        for arm, rows in arms.items():
            cell = [r for r in rows if lo <= r[field] <= hi]
            cells[arm] = (
                posterior(sum(1 for r in cell if r["bounced"]), len(cell))
                if len(cell) >= 30
                else None,
                len(cell),
                np.array([r["r"] for r in cell if np.isfinite(r["r"])]),
            )
        real, n_real, traded = cells.get("real", (None, 0, np.array([])))
        shuf, n_shuf, _ = cells.get("shuffled", (None, 0, np.array([])))
        bucket = f"{lo}" if lo == hi else f"{lo}-{hi}"
        if real is None:
            print(f"    {bucket:>12s}{n_real:>9d}   too few")
            continue
        head = f"    {bucket:>12s}{n_real:>9d}{real[0]:>8.3f}{real[1]:>7.3f}"
        if shuf is None:
            head += f"{n_shuf:>9d}{'':>8s}{'':>7s}{'':>8s}"
        else:
            head += f"{n_shuf:>9d}{shuf[0]:>8.3f}{shuf[1]:>7.3f}{real[0] - shuf[0]:>+8.3f}"
        if len(traded) >= 40:
            win, needs, mean, se, t = score(traded)
            head += f"{win:>8.3f}{needs:>8.3f}{mean:>+9.3f}{t:>7.1f}"
        print(head)


def main() -> None:
    cat = ParquetDataCatalog(CATALOGUE)
    cost_rel = spread_of(cat)
    print(f"\nmedian relative spread {cost_rel:.3e}")
    print(
        "\n########## three level definitions, one outcome, three controls ##########\n"
        f"zone entry -> bounce (same side) or break (far side), patience {PATIENCE} bars.\n"
        f"the fade: enter the bar after the touch, stop {STOP_ATR} ATR, target {TARGET_ATR}, "
        "cost charged.\n"
    )
    header = (
        f"{'level':16s}{'arm':10s}{'touch':>7s}{'p(bnc)':>8s}{'sd':>7s}  "
        f"{'trades':>7s}{'win':>8s}{'needs':>8s}{'mean R':>9s}{'se':>7s}{'t':>6s}"
    )

    clocks = (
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
        print(f"\n===== {label} =====\n")
        print(header)
        kept: dict[str, dict[str, list[dict]]] = {}
        for arm, source in (("real", cat), ("shuffled", ParquetDataCatalog(SHUFFLED))):
            got = frame(source, spec, cost_rel)
            if got is None:
                continue
            open_, high, low, close, atr, cost_r = got
            start = max(ATR_SPAN + 2, SWING_WINDOW + 1)
            builders = {
                "round": round_zones(close, offset=0.0),
                "round-placebo": round_zones(close, offset=ROUND_STEP / 2.0),
                "swing": swing_zones(high, low, close, window=SWING_WINDOW, expanding=True),
                "swing-full": swing_zones(high, low, close, window=SWING_WINDOW, expanding=False),
                "origin": origin_zones(open_, high, low, close, atr),
                "origin-merged": origin_zones(open_, high, low, close, atr, merge=True),
            }
            builders["swing-placebo"] = random_zones(close, builders["swing"], seed=11)
            builders["origin-placebo"] = random_zones(close, builders["origin"], seed=12)
            for name, zones in builders.items():
                rows = touches(high, low, close, atr, cost_r, zones, start)
                kept.setdefault(name, {})[arm] = rows
                line(name, arm, rows)

        print()
        priors = [(k, k) for k in range(6)] + [(6, 50)]
        ages = [(0, 20), (21, 60), (61, 150), (151, 400), (401, 100_000)]
        for name in ("round", "swing", "origin", "origin-merged"):
            arms = kept.get(name, {})
            if len(arms.get("real", [])) < 60:
                continue
            gradient(name, "prior", arms, priors)
            gradient(name, "age", arms, ages)
            print()

        # Does the fresh zone pay at any reward-to-risk? The bounce rate lift
        # is real; a rate is not an edge until a distance is named.
        print("\n  the fresh merged origin zone (prior=0) across targets, one-ATR stop")
        print(
            f"    {'target':>8s}{'breakeven':>11s}{'n':>8s}{'win':>8s}"
            f"{'mean R':>9s}{'se':>7s}{'t':>7s}{'shuf R':>9s}{'shuf t':>8s}"
        )
        for reward in TARGETS:
            cells = {}
            for arm in ("real", "shuffled"):
                rows = [r for r in kept.get("origin-merged", {}).get(arm, []) if r["prior"] == 0]
                cells[arm] = np.array(
                    [r[f"r{reward}"] for r in rows if np.isfinite(r[f"r{reward}"])]
                )
            if len(cells["real"]) < 40:
                print(f"    {reward:>8.2f}{'':>11s}{len(cells['real']):>8d}   too few")
                continue
            win, _needs, mean, se, t = score(cells["real"])
            tail = "      -       -"
            if len(cells["shuffled"]) >= 40:
                _w, _n, smean, _se, st = score(cells["shuffled"])
                tail = f"{smean:>+9.3f}{st:>8.1f}"
            print(
                f"    {reward:>8.2f}{1.0 / (1.0 + reward):>11.3f}{len(cells['real']):>8d}"
                f"{win:>8.3f}{mean:>+9.3f}{se:>7.3f}{t:>7.1f}{tail}"
            )

        # Osler's prediction 2, as the difference her paper reports: the
        # continuation after a break, round against arbitrary.
        print("\n  after a break, the next two bars in ATR (Osler's prediction 2)")
        for name in ("round", "round-placebo", "swing", "origin"):
            rows = kept.get(name, {}).get("real", [])
            moves = np.array([r["through"] for r in rows if np.isfinite(r.get("through", np.nan))])
            if len(moves) < 40:
                print(f"    {name:16s} n={len(moves):<6d} too few")
                continue
            se = moves.std(ddof=1) / math.sqrt(len(moves))
            print(
                f"    {name:16s} n={len(moves):<6d} mean={moves.mean():+.3f} ATR  "
                f"se={se:.3f}  t={moves.mean() / se:>5.1f}"
            )


if __name__ == "__main__":
    main()
