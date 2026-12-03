"""Impulse plus imbalance: does price return to the gap and continue the impulse?

    ./.secrets/lab.sh run research/ideas/impulse_imbalance.py

## The predicted direction, written before any data was computed

**Continuation, not fade.** After an impulse leaves an unfilled three-candle gap
behind it, price returns to the gap and the trade is taken **in the impulse's
direction**: long after a bullish impulse, short after a bearish one. The named
cause is that the impulse was a participant moving size quickly, the gap is the
liquidity they skipped, and the return fills it before the move resumes.

## Definitions, exact

* Candles `i-2`, `i-1`, `i`; the **impulse** is the middle candle `i-1`, the
  **gap** is formed when candle `i` closes.
* Bullish gap: `low[i] > high[i-2]`. Bearish gap: `high[i] < low[i-2]`.
* Impulse: same-direction candle whose body is at least `PUSH_BODY` of its range
  (the desk's push test) and whose range is at least `IMPULSE` units.
* Gap size, `G`, is a floor in units.
* The **unit** is the mean true range over bars `i-16..i-3`: it ends before the
  three-candle pattern starts, so the pattern never sizes itself.

## Causal detection, carried forward here

No unfilled-gap helper is used (`open-gap-filters-are-lookahead`: such a helper
emits only gaps still unfilled at query time and read +0.50R from hindsight). A
gap is registered at the close of candle `i`, an order rests at its near edge for
`H` bars, and a gap that later fills is still a live candidate when the order is
placed. Fills are searched only on bars `> i`.

## The trade

Limit at the near edge (`low[i]` for a bullish gap). A bar that opens through the
edge fills at its open. Stop 1 unit, target 2 units, time exit `HOLD` bars after
the fill. On the fill bar only the stop is credited (the bar does not say whether
the touch or the high came first); when a bar spans both stop and target the stop
wins. Break-even on a walk is a win rate of 1/3, so a gross mean of zero is the
null, and the cost is subtracted after: `round trip / unit` in R.

## Arms, each on the same code path

* **real**: the gap edge.
* **placebo B (primary)**: an impulse of the same class and side with **no gap**
  (`low[i] <= high[i-2]`), the order placed at the same distance from the close in
  units. Same geometry, no imbalance at the level. The nearest-distance match is
  drawn from the five closest candidates.
* **placebo A**: a random bar at the same hour of day, the same distance. This is
  the geometry a walk produces (`a-return-rate-is-geometry`).
* **direction-shuffled twin**: the real events and real fill levels with a random
  side (200 draws).

## Controls on timing

Every feature is read from candles closed at the decision. Trades are mapped by
bar index, never by timestamp lookup. `audit_timing` recomputes the events on a
prefix and on the whole series and asserts the prefix events are identical.

## Pre-stated grid (28 cells: 7 feeds x 4 configs)

`G` in (0.10, 0.25), `H` in (24, 96); timeframe 15m only; impulse floor, body
share, stop, target and hold fixed. Primary config: `G=0.25, H=96`.

## Keep bar, fixed before looking

50 or more trades, **net** mean R above zero, and beating placebo B by a
day-blocked z above 2, on the primary config, per feed.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1]))

from origin_returns import PUSH_N, origins, units  # noqa: E402

from research.harness.venue import quoted  # noqa: E402

CACHE = Path.home() / "till_infinity/data/seqlab"
FEEDS = ("EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "XAUUSD", "BTCUSD")
LIMIT = 60_000
BAR_SECONDS = 900
PUSH_BODY = 0.65
IMPULSE = 1.5
BACK = 14
STOP, TARGET, HOLD = 1.0, 2.0, 96
GAPS = (0.10, 0.25)
REACH = (24, 96)
PRIMARY = (0.25, 96)
DRAWS = 200
SEED = 20261203
GATE = 0.10
MIN_TRADES = 50


def load(name: str) -> dict[str, np.ndarray] | None:
    path = CACHE / f"{name}.15m.npz"
    if not path.exists():
        return None
    with np.load(path) as bundle:
        order = np.argsort(bundle["time"])
        got = {
            k: np.asarray(bundle[k], dtype=float)[order]
            for k in ("time", "open", "high", "low", "close")
        }
    keep = (got["high"] >= got["low"]) & (got["low"] > 0)
    return {k: v[keep][-LIMIT:] for k, v in got.items()}


def unit_series(bars: dict[str, np.ndarray]) -> np.ndarray:
    """`unit[i]`: mean true range over bars `i-16..i-3`, NaN before it exists."""
    high, low, close = bars["high"], bars["low"], bars["close"]
    prior = np.concatenate(([close[0]], close[:-1]))
    tr = np.maximum.reduce([high - low, np.abs(high - prior), np.abs(low - prior)])
    csum = np.concatenate(([0.0], np.cumsum(tr)))
    out = np.full(len(tr), np.nan)
    for_i = np.arange(len(tr))
    ok = for_i >= BACK + 3
    hi = for_i[ok] - 3 + 1  # exclusive end, bar i-3 included
    out[ok] = (csum[hi] - csum[hi - BACK]) / BACK
    return out


def detect(bars: dict[str, np.ndarray], gap_floor: float) -> dict[str, np.ndarray]:
    """Gap events and gap-free impulses, from candles closed at `i`.

    Returns arrays for `real` (gap >= floor) and `free` (impulse, no gap), as
    index `i`, side, edge level, distance of close from the edge in units.
    """
    o, h, low, c, t = (bars[k] for k in ("open", "high", "low", "close", "time"))
    u = unit_series(bars)
    n = len(c)
    i = np.arange(2, n)
    contiguous = (t[i] - t[i - 2]) == 2 * BAR_SECONDS
    mid_range = h[i - 1] - low[i - 1]
    body = c[i - 1] - o[i - 1]
    unit = u[i]
    good = contiguous & np.isfinite(unit) & (unit > 0) & (mid_range > 0)
    big = mid_range >= IMPULSE * unit
    strong = np.abs(body) >= PUSH_BODY * mid_range
    up = good & big & strong & (body > 0)
    dn = good & big & strong & (body < 0)
    gap_up = low[i] - h[i - 2]
    gap_dn = low[i - 2] - h[i]
    out: dict[str, np.ndarray] = {}
    for tag, floor in (("real", gap_floor), ("free", None)):
        idx, side, edge = [], [], []
        for s, mask, gap in ((1, up, gap_up), (-1, dn, gap_dn)):
            if floor is not None:
                sel = mask & (gap >= floor * unit)
            else:
                sel = mask & (gap <= 0)
            pos = i[sel]
            idx.append(pos)
            side.append(np.full(pos.size, s))
            edge.append(low[pos] if s > 0 else h[pos])
        idx = np.concatenate(idx)
        side = np.concatenate(side)
        edge = np.concatenate(edge)
        order = np.argsort(idx, kind="stable")
        idx, side, edge = idx[order], side[order], edge[order]
        dist = side * (c[idx] - edge) / u[idx]
        out[tag] = np.rec.fromarrays(
            [idx, side, edge, dist, u[idx]],
            names="idx,side,edge,dist,unit",
        )
    return out


def simulate(
    bars: dict[str, np.ndarray], at: int, side: int, level: float, unit: float, reach: int
) -> tuple[float, int] | None:
    """Gross R of a limit at `level` placed after bar `at` closes, or None unfilled."""
    o, h, low, c = bars["open"], bars["high"], bars["low"], bars["close"]
    n = len(c)
    for j in range(at + 1, min(at + 1 + reach, n)):
        touched = low[j] <= level if side > 0 else h[j] >= level
        if not touched:
            continue
        entry = min(level, o[j]) if side > 0 else max(level, o[j])
        stop = entry - side * STOP * unit
        target = entry + side * TARGET * unit
        hit_stop = low[j] <= stop if side > 0 else h[j] >= stop
        if hit_stop:
            return -STOP, j
        end = min(j + HOLD, n - 1)
        if j + HOLD > n - 1:
            return None
        for k in range(j + 1, end + 1):
            s_hit = low[k] <= stop if side > 0 else h[k] >= stop
            if s_hit:
                return -STOP, j
            t_hit = h[k] >= target if side > 0 else low[k] <= target
            if t_hit:
                return TARGET, j
        return side * (c[end] - entry) / unit, j
    return None


def stats(values: np.ndarray, days: np.ndarray) -> tuple[int, float, float, float]:
    """`(n, mean, se, day-blocked se)`."""
    n = values.size
    if n < 2:
        return n, float("nan"), float("nan"), float("nan")
    mean = float(values.mean())
    se = float(values.std(ddof=1) / np.sqrt(n))
    sums = {}
    for d, v in zip(days, values - mean, strict=True):
        sums[d] = sums.get(d, 0.0) + float(v)
    blocked = float(np.sqrt(sum(s * s for s in sums.values())) / n)
    return n, mean, se, blocked


def trades(bars, evs, reach, rng, mode: str, pool=None, hours=None):
    """R per event for one arm.

    `real`: the event's own level. `free`: matched no-gap impulse. `hour`:
    random same-hour bar. Each returns `(gross, day, event_index, filled_at)`.
    """
    c, unit_all, t = bars["close"], unit_series(bars), bars["time"]
    out = []
    for e in evs:
        if mode == "real":
            at, level, side, unit = int(e.idx), float(e.edge), int(e.side), float(e.unit)
        elif mode == "free":
            cand = pool[pool.side == e.side]
            if cand.size < 5:
                continue
            near = np.argsort(np.abs(cand.dist - e.dist))[:5]
            p = cand[int(rng.choice(near))]
            at, unit, side = int(p.idx), float(p.unit), int(e.side)
            level = c[at] - side * e.dist * unit
        else:
            hr = int(t[int(e.idx)] // 3600 % 24)
            choices = hours[hr]
            at = int(rng.choice(choices))
            unit, side = float(unit_all[at]), int(e.side)
            level = c[at] - side * e.dist * unit
        got = simulate(bars, at, side, level, unit, reach)
        if got is None:
            continue
        out.append((got[0], int(t[got[1]] // 86400), at, got[1], unit))
    return out


def fmt(label, vals, days):
    n, m, se, bse = stats(np.array(vals), np.array(days))
    return n, m, bse, f"{label:<14}n={n:>5} mean={m:>+7.3f} se={se:.3f} dse={bse:.3f}"


def audit_timing(bars) -> str:
    """Events on a prefix must equal the whole series' events inside it."""
    cut = len(bars["close"]) * 7 // 10
    head = {k: v[:cut] for k, v in bars.items()}
    a, b = detect(head, 0.25)["real"], detect(bars, 0.25)["real"]
    b = b[b.idx < cut]
    same = (
        a.size == b.size
        and np.array_equal(a.idx, b.idx)
        and np.allclose(a.edge, b.edge)
        and np.allclose(a.unit, b.unit)
        and np.allclose(a.dist, b.dist)
    )
    ua, ub = unit_series(head), unit_series(bars)[:cut]
    assert same and np.allclose(ua, ub, equal_nan=True), "timing audit failed"
    return f"prefix {cut} bars: {a.size} events identical to the full series' events"


def overlap(bars, real, free) -> str:
    """Share of gap impulses (candle idx-1) that sit inside a displacement push."""
    ori = origins(bars, units(bars), "origin")
    push = {}
    for i, _, _, up in ori:
        for j in range(i + 1, i + 1 + PUSH_N):
            push[j] = 1 if up else -1

    def share(evs):
        if evs.size == 0:
            return float("nan")
        hit = [push.get(int(e.idx) - 1) == int(e.side) for e in evs]
        return float(np.mean(hit))

    gap_idx = {int(e.idx) - 1: int(e.side) for e in real}
    linked = sum(
        1
        for i, _, _, up in ori
        if any(gap_idx.get(j) == (1 if up else -1) for j in range(i + 1, i + 1 + PUSH_N))
    )
    return (
        f"origins={len(ori)} gap-events-in-push={100 * share(real):.1f}% "
        f"(no-gap impulses {100 * share(free):.1f}%) "
        f"origins-with-a-gap-impulse={100 * linked / max(len(ori), 1):.1f}%"
    )


def main() -> None:
    print(__doc__.split("## Definitions")[0])
    cells = 0
    for name in FEEDS:
        bars = load(name)
        if bars is None:
            print(f"{name}: no cached 15m series")
            continue
        n = len(bars["close"])
        first = np.datetime64(int(bars["time"][0]), "s")
        last = np.datetime64(int(bars["time"][-1]), "s")
        spread = quoted(name)
        print(f"\n=== {name}: {n:,} bars {first} to {last}; quoted round trip {spread:.6g}")
        print("  timing audit:", audit_timing(bars))
        rng = np.random.default_rng(SEED)
        t = bars["time"]
        u = unit_series(bars)
        hours: dict[int, np.ndarray] = {}
        ok = np.isfinite(u) & (u > 0)
        ok[: BACK + 5] = False
        for hr in range(24):
            hours[hr] = np.flatnonzero(ok & (t // 3600 % 24 == hr))
        for gap_floor in GAPS:
            ev = detect(bars, gap_floor)
            real, free = ev["real"], ev["free"]
            rate = 1000 * real.size / n
            for reach in REACH:
                cells += 1
                tag = " PRIMARY" if (gap_floor, reach) == PRIMARY else ""
                print(
                    f"\n  G={gap_floor} H={reach}{tag}: events {real.size} "
                    f"({rate:.1f} per 1,000 bars), no-gap impulses {free.size}"
                )
                arms = {
                    "real": trades(bars, real, reach, rng, "real"),
                    "placebo B": trades(bars, real, reach, rng, "free", pool=free),
                    "placebo A": trades(bars, real, reach, rng, "hour", hours=hours),
                }
                fills = len(arms["real"])
                print(f"    fill rate {100 * fills / max(real.size, 1):.1f}%")
                stat = {}
                for label, rows in arms.items():
                    r = [x[0] for x in rows]
                    d = [x[1] for x in rows]
                    nn, m, bse, line = fmt(label, r, d)
                    stat[label] = (nn, m, bse)
                    print("   ", line)
                if arms["real"]:
                    gross = np.array([x[0] for x in arms["real"]])
                    days = np.array([x[1] for x in arms["real"]])
                    units_ = np.array([x[4] for x in arms["real"]])
                    cost = spread / units_ if np.isfinite(spread) else np.full(gross.size, np.nan)
                    share = cost / TARGET
                    net = gross - cost
                    nn, m, _, bse = stats(net, days)
                    inside = float(np.mean(share <= GATE)) if np.isfinite(spread) else float("nan")
                    print(
                        f"    cost: median round trip {np.median(cost):.3f}R = "
                        f"{100 * np.median(share):.1f}% of target (gate {100 * GATE:.0f}%), "
                        f"{100 * inside:.0f}% of trades inside; net mean {m:+.3f} dse {bse:.3f}"
                    )
                    win = float(np.mean(gross > 0))
                    print(f"    win rate {win:.3f} against 1/3 on a walk")
                    for label in ("placebo B", "placebo A"):
                        _, pm, pb = stat[label]
                        diff = stat["real"][1] - pm
                        se = np.hypot(stat["real"][2], pb)
                        print(f"    real - {label}: {diff:+.3f} (z {diff / se:+.2f})")
                    # direction-shuffled twin: same events, same levels, random side
                    flips = []
                    for e in real:
                        got = simulate(
                            bars, int(e.idx), -int(e.side), float(e.edge), float(e.unit), reach
                        )
                        flips.append(None if got is None else got[0])
                    mine = []
                    for e in real:
                        got = simulate(
                            bars, int(e.idx), int(e.side), float(e.edge), float(e.unit), reach
                        )
                        mine.append(None if got is None else got[0])
                    pairs = [
                        (a, b)
                        for a, b in zip(mine, flips, strict=True)
                        if a is not None and b is not None
                    ]
                    if pairs:
                        arr = np.array(pairs)
                        draws = [
                            float(arr[np.arange(len(arr)), rng.integers(0, 2, len(arr))].mean())
                            for _ in range(DRAWS)
                        ]
                        print(
                            f"    shuffled twin ({len(arr)} paired fills): real side {arr[:, 0].mean():+.3f}, "
                            f"opposite {arr[:, 1].mean():+.3f}, twin {np.mean(draws):+.3f} sd {np.std(draws):.3f}"
                        )
                    if (gap_floor, reach) == PRIMARY:
                        order = np.argsort([x[2] for x in arms["real"]])
                        half = len(order) // 2
                        g = gross[order]
                        print(
                            f"    halves (gross): first {g[:half].mean():+.3f} second {g[half:].mean():+.3f}"
                        )
                        bar_ok = (
                            nn >= MIN_TRADES
                            and m > 0
                            and (stat["real"][1] - stat["placebo B"][1])
                            / np.hypot(stat["real"][2], stat["placebo B"][2])
                            > 2
                        )
                        print(f"    KEEP BAR: {'CLEARED' if bar_ok else 'failed'}")
                if (gap_floor, reach) == PRIMARY:
                    print("    overlap with displacement origins:", overlap(bars, real, free))
    print(f"\ncells run: {cells} (7 feeds x {len(GAPS)} G x {len(REACH)} H)")


if __name__ == "__main__":
    main()
