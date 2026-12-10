"""What the move after a level bounce actually looks like, and whether any exit pays.

`research/docs/levels-papers.md` closes on a negative with one hole in it.
Three level definitions were measured, one of them reproduced its paper, and
every one of them failed to make money - but every arm there priced the touch
through a **fixed bracket**: one ATR of stop, a target swept from 0.5 to 2.0.
Across four clocks and five targets the measured win rate came out equal to
`1 / (1 + target)` to sampling error in all twenty cells, which is exactly
what a driftless price does. The conclusion drawn was that the level
contributes nothing.

That conclusion is one step too strong, and this file is the step. A bracket
reports a single bit - which barrier was touched first - and discards the
shape of the path that got there. Two completely different markets produce the
same bit: one where price drifts half an ATR the right way and stalls, and one
where it runs two ATR and comes back. The first is tradable with a near exit
and the second is not tradable at all, and a 1:2 bracket calls them both a
loss. `the-origin-picks-a-distance-not-a-probability` is the note that keeps
raising this; `a-fade-win-rate-is-structural` is the note that says the
bracket's own geometry supplies the win rate. Neither says what the
distribution of the move is.

So this measures the distribution.

## What is measured

For every resolved touch of a level, entered **at the open of the bar after
the touch** and never at the close that decided it
(`fill-at-the-deciding-close-fakes-reversion` cost two thirds of a 5m edge
once; `levels_papers.py` fills at `close[i]`, which is that close, and the bias
runs in the fade's favour - so its negative result is the conservative one):

1. **The excursion quantiles.** Maximum favourable and maximum adverse
   excursion in ATR, at 1, 2, 4, 8, 16 and 48 bars. This is the shape, stated
   as numbers: if the median favourable excursion at 48 bars is 0.4 ATR and
   the median adverse is 0.7, no bracket can pay and the reason is visible
   rather than inferred.
2. **The time exit.** Mean R from holding k bars with **no stop at all**, cost
   charged. The purest reading on whether there is drift after a bounce, and
   the one exit whose expectancy a barrier cannot manufacture: a stop and a
   target can only redistribute a path's mean, never create one.
3. **The first-passage surface.** For every stop in `STOPS` and target in
   `TARGETS`, the probability the target is reached first, against the
   driftless benchmark `s / (s + t)`, and the mean R after cost. The twenty
   cells of the earlier file become forty-eight, and the question becomes
   whether *any* geometry beats its own benchmark rather than whether one
   does.

## The three things that would make this measurement a lie

**Conditioning on the bounce is look-ahead.** Whether a touch resolves as a
bounce is known only after it resolves, so the tradable population is **every
touch**, taken in the fade direction. The bounce-only arm is reported beside
it and labelled `oracle`, because it is useful as a ceiling - it says what a
perfect bounce filter would be worth, which bounds what any real filter could
be worth - and useless as a strategy.

**Overlapping forward windows inflate every t.** At 48 bars of patience, two
touches eleven bars apart share 37 bars of outcome.
`overlapping-outcome-windows-leak` has direction AUC collapsing from 0.79 to
0.51 on exactly this. The P&L arms here therefore accept a touch only when it
starts at least `HORIZON` bars after the last accepted one, and the quantile
arms, where overlap costs nothing but an honest `n`, use every touch and say
so.

**A grid of forty-eight cells will contain a winner.** The control for a
search is the same search: the shuffled market's own best cell is printed
beside the real one, so "the best geometry earns +0.04 R" can be read against
what the best geometry earns when there is nothing to find.
"""

from __future__ import annotations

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
SWING_WINDOW = 60
IMPULSE_BODY = 1.5
#: Bars a touch has to resolve into a bounce or a break before it is dropped.
#: `levels_papers.py`'s value, kept so the touch populations are the same ones.
PATIENCE = 48
#: The outcome horizon, in bars: how long the excursion is followed. Equal to
#: `PATIENCE` on purpose - a trade that outlives the window its own touch was
#: resolved in would be measured over a period the touch no longer describes.
HORIZON = 48
#: Where the excursion is read, in bars after entry.
MARKS = (1, 2, 4, 8, 16, 48)
#: The first-passage grid, in ATR. `STOPS` reaches below the one ATR every
#: earlier arm used, which is how it was found that **it should not**: see
#: `paths` on the tie rule. The tight rows are kept because the shuffled arm
#: beside them is what identifies them as artefact, and a grid that quietly
#: started at one ATR would hide the reason it does.
STOPS = (0.25, 0.5, 0.75, 1.0, 1.5, 2.0)
TARGETS = (0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0)
#: The distinct barrier distances, so each touch's forward walk records a
#: first-crossing bar per distance once and every (stop, target) pair is then
#: answered by comparing two integers.
LEVELS = tuple(sorted(set(STOPS) | set(TARGETS)))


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


def score(net: np.ndarray) -> tuple[float, float, float]:
    """Mean, standard error and t of a sample of R."""
    if len(net) < 2:
        return (float("nan"), float("nan"), float("nan"))
    mean = float(np.mean(net))
    se = float(np.std(net, ddof=1) / np.sqrt(len(net)))
    return (mean, se, mean / se if se > 0 else 0.0)


def swing_zones(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    *,
    window: int,
) -> dict[int, tuple[float, float, int]]:
    """Chung and Bellotti's rolling extreme, keyed on the bar that set it.

    The key is the extreme's own bar and not its price:
    `a-level-study-is-a-study-of-its-key` records a rounded-price key reversing
    this paper's result by letting two different extremes collide.
    """
    n = len(close)
    moves = np.abs(np.diff(close, prepend=close[0]))
    out: dict[int, tuple[float, float, int]] = {}
    for i in range(window, n):
        gamma = float(np.mean(moves[1 : i + 1]))
        if gamma <= 0:
            continue
        lo = float(np.min(low[i - window : i]))
        hi = float(np.max(high[i - window : i]))
        low_at = i - window + int(np.argmin(low[i - window : i]))
        high_at = i - window + int(np.argmax(high[i - window : i]))
        if abs(close[i] - lo) <= abs(close[i] - hi):
            near, at = lo, low_at
        else:
            near, at = hi, high_at
        out[i] = (near - gamma, near + gamma, at)
    return out


def origin_zones(
    open_: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    atr: np.ndarray,
) -> dict[int, tuple[float, float, int]]:
    """The desk's transition zone, with overlapping zones folded together.

    Merging is not optional here. Without it,
    `a-level-study-is-a-study-of-its-key` records 9,259 "fresh" touches at 5m
    becoming 308, because a displacement out of a long-traded area draws a new
    zone over tested ground and resets its count.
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
                if (close[k] < open_[k]) if up else (close[k] > open_[k]):
                    base = k
                    break
            if base is not None:
                lo, hi = float(low[base]), float(high[base])
                key = base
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
    zones: dict[int, tuple[float, float, int]],
    *,
    seed: int,
) -> dict[int, tuple[float, float, int]]:
    """The real zone mirrored through the current price: same width, same
    distance, no level. The arm `a-return-rate-is-geometry` exists for."""
    rng = np.random.default_rng(seed)
    out: dict[int, tuple[float, float, int]] = {}
    for i, (lo, hi, key) in zones.items():
        mid = (lo + hi) / 2.0
        gap = mid - close[i]
        if abs(gap) < 1e-12:
            gap = (hi - lo) * float(rng.uniform(0.5, 1.5))
        centre = close[i] - gap
        half = (hi - lo) / 2.0
        out[i] = (centre - half, centre + half, key)
    return out


def paths(
    open_: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    atr: np.ndarray,
    cost_r: np.ndarray,
    zones: dict[int, tuple[float, float, int]],
    start: int,
    *,
    delay: int = 1,
) -> list[dict]:
    """Every resolved touch, with the whole forward path recorded.

    `delay` is how many bars after the touch the fill happens: 1 is the bar
    after, which is the convention every other arm on this desk uses.

    It was added to test a wrong guess, and the result is worth more than the
    guess was. A symmetric quarter-ATR bracket resolved against the fade 0.188
    more often than a driftless walk would, and the reading taken from that
    was that the push which produced the touch had not finished - so waiting
    should remove it. **It does not.** The skew is flat across delays of 1, 2,
    4, 8 and 16 bars, and the shuffled market shows it just as strongly
    (-0.087 to -0.105 at 5m, also flat). It is the within-bar tie rule: at a
    quarter ATR, one bar's range routinely spans both barriers, this file
    resolves that against the trade, and the skew is that rule firing. It
    disappears by one ATR - +0.020 real and -0.002 shuffled at 5m - which is
    where a barrier starts to exceed a typical bar's range.

    So **no cell of the surface with a stop under about one ATR is a
    measurement of the market**, on this data or any other built from bars.
    `rehung-bar-shapes-break-bar-derived-nulls` is the same lesson from the
    other end: sub-bar path order is not in an OHLC row, and a test that needs
    it is measuring the convention that supplied it.

    `levels_papers.touches` is the same episode logic - one entry per visit,
    the level not re-entered until price has left - so the touch populations
    are comparable between the two files. What differs is the outcome: this
    keeps the excursions and the first-crossing bar of each barrier distance,
    not one bracket's verdict.
    """
    n = len(close)
    seen: dict[int, int] = defaultdict(int)
    born: dict[int, int] = {}
    # The regime measure every feature row carries: this bar's ATR against its
    # own trailing mean, so "a wide zone" is separable from "a loud market".
    # `auc-is-free-on-volatility-targets` is the note for why that separation
    # has to be available to a model rather than left implicit - a target that
    # correlates with volatility scores 0.805 on volatility alone and 0.525
    # once the strata are held.
    span = 200
    trailing = np.array([np.mean(atr[max(0, k - span) : k]) if k > 0 else atr[0] for k in range(n)])
    out: list[dict] = []
    i = start
    inside_until = -1
    while i < n - HORIZON - delay - 2:
        zone = zones.get(i)
        if zone is None or i < inside_until:
            i += 1
            continue
        lo, hi, key = zone
        born.setdefault(key, i)
        if not (low[i] <= hi and high[i] >= lo):
            i += 1
            continue
        prev = close[i - 1]
        if lo <= prev <= hi:
            i += 1
            continue
        from_below = prev < lo
        unit = atr[i]
        if unit <= 0 or not np.isfinite(cost_r[i]):
            i += 1
            continue

        # Resolve the touch, exactly as the earlier file does, so `bounced` is
        # the same label. It is recorded and never traded on: knowing it at
        # entry is the look-ahead the `oracle` arm is named for.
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

        # The fade, filled at the next bar's open. Favourable is the direction
        # the level is supposed to send price.
        side = -1.0 if from_below else 1.0
        if i + delay >= n:
            i += 1
            continue
        entry = float(open_[i + delay])
        cost = float(cost_r[i])

        fav_marks: dict[int, float] = {}
        adv_marks: dict[int, float] = {}
        close_marks: dict[int, float] = {}
        first: dict[float, int] = {}
        rmax_f = 0.0
        rmax_a = 0.0
        last = min(i + delay + HORIZON, n)
        for step, j in enumerate(range(i + delay, last), start=1):
            if side > 0:
                up = (float(high[j]) - entry) / unit
                down = (entry - float(low[j])) / unit
            else:
                up = (entry - float(low[j])) / unit
                down = (float(high[j]) - entry) / unit
            rmax_f = max(rmax_f, up)
            rmax_a = max(rmax_a, down)
            for distance in LEVELS:
                if distance not in first and rmax_f >= distance:
                    first[distance] = step
                key_a = -distance
                if key_a not in first and rmax_a >= distance:
                    first[key_a] = step
            if step in MARKS:
                fav_marks[step] = rmax_f
                adv_marks[step] = rmax_a
                close_marks[step] = side * (float(close[j]) - entry) / unit

        # Everything a model may read, all of it known at the close of the
        # touch bar and so available before the fill at `i + delay`. Hour of
        # day is **deliberately absent**: `seasonality-belongs-on-q` puts the
        # time-of-day effect on the volatility clock and not on a return, and
        # a bounce label is a return's relative, so it would go in only with
        # the weekday control that note demands.
        into = 1.0 if from_below else -1.0
        band = max(hi - lo, 1e-12)
        if from_below:
            depth = (float(high[i]) - lo) / band
        else:
            depth = (hi - float(low[i])) / band
        back = close[max(i - 6, 0)]
        feats = {
            "prior": float(seen[key]),
            "age": float(i - born[key]),
            "width": band / unit,
            "reach": abs(float(close[i]) - float(close[i - 1])) / unit,
            "run": (float(close[i]) - float(back)) / unit * into,
            "vol": float(atr[i] / trailing[i]) if trailing[i] > 0 else 1.0,
            "resistance": 1.0 if from_below else 0.0,
            "body": (float(close[i]) - float(open_[i])) / unit * into,
            "depth": min(max(depth, 0.0), 2.0),
        }

        out.append(
            {
                "bar": i,
                # The bar the touch resolved on. Needed by anything that
                # learns from the label in time order: the label is not
                # knowable until here, and a learner taught it at `bar` is
                # being handed up to `PATIENCE` bars of the future.
                "left": int(left),
                "prior": seen[key],
                "bounced": bool(bounced),
                "feats": feats,
                "cost": cost,
                "fav": fav_marks,
                "adv": adv_marks,
                "net": close_marks,
                "first": first,
            }
        )
        seen[key] += 1
        inside_until = left + 1
        i = left + 1
    return out


def spaced(rows: list[dict]) -> list[dict]:
    """Touches whose forward windows do not overlap, in time order.

    The greedy earliest-first choice, which is deterministic and does not look
    at any outcome - a selection that preferred, say, the touches with the most
    room would be selecting on volatility.
    """
    out: list[dict] = []
    free = -1
    for row in rows:
        if row["bar"] >= free:
            out.append(row)
            free = row["bar"] + HORIZON
    return out


def quantiles(label: str, rows: list[dict]) -> None:
    """Excursion quantiles in ATR, at each mark."""
    if len(rows) < 40:
        print(f"  {label:22s}{len(rows):>7d}   too few")
        return
    print(f"  {label:22s}{len(rows):>7d}")
    print(
        f"    {'bars':>5s} | {'fav p25':>8s}{'fav p50':>8s}{'fav p75':>8s} | "
        f"{'adv p25':>8s}{'adv p50':>8s}{'adv p75':>8s} | {'fav-adv p50':>12s}"
    )
    for mark in MARKS:
        fav = np.array([r["fav"][mark] for r in rows if mark in r["fav"]])
        adv = np.array([r["adv"][mark] for r in rows if mark in r["adv"]])
        if len(fav) < 40:
            continue
        f25, f50, f75 = np.percentile(fav, [25, 50, 75])
        a25, a50, a75 = np.percentile(adv, [25, 50, 75])
        print(
            f"    {mark:>5d} | {f25:>8.3f}{f50:>8.3f}{f75:>8.3f} | "
            f"{a25:>8.3f}{a50:>8.3f}{a75:>8.3f} | {f50 - a50:>+12.3f}"
        )


def time_exit(label: str, rows: list[dict]) -> None:
    """Mean R from holding k bars with no stop, cost charged."""
    if len(rows) < 40:
        print(f"  {label:22s}{len(rows):>7d}   too few")
        return
    cells = []
    for mark in MARKS:
        net = np.array([r["net"][mark] - r["cost"] for r in rows if mark in r["net"]])
        if len(net) < 40:
            cells.append("        -       ")
            continue
        mean, _se, t = score(net)
        cells.append(f"{mean:>+9.3f}{t:>7.1f}")
    print(f"  {label:22s}{len(rows):>7d}  " + "".join(cells))


def surface(rows: list[dict]) -> dict[tuple[float, float], tuple[float, float, float, int]]:
    """Every (stop, target): P(target first | resolved), mean R after cost, t.

    A barrier crossed in the same bar as the other is resolved **against** the
    trade, which is the only tie rule that cannot flatter a result.

    The probability is conditioned on one of the two barriers actually being
    reached inside the horizon, because `stop / (stop + target)` is the
    first-passage probability of a driftless walk with **no** time limit. A
    raw fraction over all touches would fall below the benchmark for a wide
    pair purely because the horizon ran out, which is a statement about 48
    bars and not about drift. The unresolved ones are still in `mean`, closed
    out at the horizon, where they belong.
    """
    out: dict[tuple[float, float], tuple[float, float, float, int]] = {}
    for stop in STOPS:
        for target in TARGETS:
            nets = []
            hits = 0
            resolved = 0
            for row in rows:
                tf = row["first"].get(target)
                ta = row["first"].get(-stop)
                if tf is None and ta is None:
                    # Neither barrier inside the horizon: closed out at the
                    # horizon, which is the honest outcome rather than a drop.
                    nets.append(row["net"][MARKS[-1]] - row["cost"])
                    continue
                resolved += 1
                if ta is None or (tf is not None and tf < ta):
                    hits += 1
                    nets.append(target - row["cost"])
                else:
                    nets.append(-stop - row["cost"])
            net = np.array(nets)
            if len(net) < 40 or resolved < 40:
                continue
            mean, _se, t = score(net)
            out[(stop, target)] = (hits / resolved, mean, t, len(net))
    return out


def show_surface(label: str, grid, shuffled) -> None:
    """The real surface's mean R, with the driftless benchmark it has to beat."""
    if not grid:
        print(f"  {label}: too few")
        return
    print(f"\n  {label}: mean R by stop and target, cost charged")
    print("    " + f"{'stop':>6s}" + "".join(f"{t:>9.2f}" for t in TARGETS))
    for stop in STOPS:
        cells = []
        for target in TARGETS:
            found = grid.get((stop, target))
            cells.append("        -" if found is None else f"{found[1]:>+9.3f}")
        print(f"    {stop:>6.2f}" + "".join(cells))
    print("\n    P(target first) minus the driftless benchmark stop/(stop+target)")
    print("    " + f"{'stop':>6s}" + "".join(f"{t:>9.2f}" for t in TARGETS))
    for stop in STOPS:
        cells = []
        for target in TARGETS:
            found = grid.get((stop, target))
            if found is None:
                cells.append("        -")
                continue
            cells.append(f"{found[0] - stop / (stop + target):>+9.3f}")
        print(f"    {stop:>6.2f}" + "".join(cells))
    best = max(grid.items(), key=lambda kv: kv[1][1])
    (stop, target), (_win, mean, t, n) = best
    print(
        f"\n    best real cell: stop {stop:.2f} target {target:.2f} "
        f"-> {mean:+.3f} R, t {t:.1f}, n {n}"
    )
    if shuffled:
        (s2, t2), (_w2, m2, tt2, n2) = max(shuffled.items(), key=lambda kv: kv[1][1])
        print(
            f"    best shuffled cell: stop {s2:.2f} target {t2:.2f} "
            f"-> {m2:+.3f} R, t {tt2:.1f}, n {n2}"
        )
        real_mean = float(np.mean([v[1] for v in grid.values()]))
        shuf_mean = float(np.mean([v[1] for v in shuffled.values()]))
        print(f"    surface average: real {real_mean:+.3f} R, shuffled {shuf_mean:+.3f} R")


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


def main() -> None:
    cat = ParquetDataCatalog(CATALOGUE)
    cost_rel = spread_of(cat)
    print(f"\nmedian relative spread {cost_rel:.3e}")
    print(
        "\n##### the shape of the move after a level touch, and every exit on it #####\n"
        f"entry at the open of the bar after the touch, horizon {HORIZON} bars, "
        "excursions in ATR.\n"
        "tradable = every resolved touch. oracle = the ones that bounced, which is "
        "look-ahead\nand is here only as a ceiling on what a perfect filter could be "
        "worth.\n"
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
        print(f"\n{'=' * 78}\n===== {label} =====\n")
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
            builders["origin-placebo"] = random_zones(close, builders["origin"], seed=12)
            for name, zones in builders.items():
                rows = paths(open_, high, low, close, atr, cost_r, zones, start)
                kept.setdefault(name, {})[arm] = rows

        for name in ("swing", "origin"):
            arms = kept.get(name, {})
            real = arms.get("real", [])
            shuf = arms.get("shuffled", [])
            placebo = kept.get(f"{name}-placebo", {}).get("real", [])
            if not real:
                continue
            print(f"\n----- {name} -----")

            print("\n  excursion quantiles, every touch (overlapping windows)")
            quantiles("tradable real", real)
            quantiles("oracle real", [r for r in real if r["bounced"]])
            quantiles("tradable shuffled", shuf)
            quantiles("tradable placebo", placebo)

            print("\n  the time exit: mean R and t at each mark, no stop")
            print(f"  {'arm':22s}{'n':>7s}  " + "".join(f"{f'{m}b':>9s}{'t':>7s}" for m in MARKS))
            wide_real = spaced(real)
            time_exit("tradable real", wide_real)
            time_exit("oracle real", spaced([r for r in real if r["bounced"]]))
            time_exit("tradable shuffled", spaced(shuf))
            time_exit("tradable placebo", spaced(placebo))

            show_surface(
                "tradable real, non-overlapping",
                surface(wide_real),
                surface(spaced(shuf)),
            )


#: The entry delays swept by `delay_sweep`, in bars after the touch.
DELAYS = (1, 2, 4, 8, 16)
#: The symmetric brackets the skew is read on. A symmetric pair has a
#: driftless benchmark of exactly 0.5 whatever the distance, so the excess is
#: the skew itself with no geometry mixed into it - and reading it at three
#: distances says whether the skew is a short-range effect or a whole-horizon
#: one, which is the difference between an entry problem and a level problem.
SYMMETRIC = (0.25, 0.5, 1.0)


def delay_sweep() -> None:
    """Does waiting remove the adverse short-distance skew, or is it the level?

    One zone source - `swing`, the one that reproduced its paper - and the
    shuffled arm beside it, because a skew that the shuffled market also shows
    is bar geometry rather than order flow.
    """
    cat = ParquetDataCatalog(CATALOGUE)
    cost_rel = spread_of(cat)
    print(f"\nmedian relative spread {cost_rel:.3e}")
    print(
        "\n########## does waiting fix the entry? swing levels, by entry delay ##########\n"
        "skew = P(target first) - 0.5 on a symmetric bracket. negative means the move\n"
        "right after a touch runs against the fade.\n"
    )
    clocks = (
        ("4-HOUR-LAST-EXTERNAL", "4h"),
        ("1-HOUR-LAST-EXTERNAL", "1h"),
        ("15-MINUTE-LAST-EXTERNAL", "15m"),
        ("5-MINUTE-LAST-EXTERNAL", "5m"),
    )
    for spec, label in clocks:
        print(f"\n===== {label} =====\n")
        print(
            f"  {'arm':10s}{'delay':>6s}{'n':>7s}"
            + "".join(f"{f'skew {d}':>11s}" for d in SYMMETRIC)
            + f"{'48b R':>9s}{'t':>6s}{'best R':>9s}{'t':>6s}{'at':>12s}"
        )
        for arm, source in (("real", cat), ("shuffled", ParquetDataCatalog(SHUFFLED))):
            got = frame(source, spec, cost_rel)
            if got is None:
                continue
            open_, high, low, close, atr, cost_r = got
            start = max(ATR_SPAN + 2, SWING_WINDOW + 1)
            zones = swing_zones(high, low, close, window=SWING_WINDOW)
            for delay in DELAYS:
                rows = spaced(
                    paths(open_, high, low, close, atr, cost_r, zones, start, delay=delay)
                )
                if len(rows) < 40:
                    print(f"  {arm:10s}{delay:>6d}{len(rows):>7d}   too few")
                    continue
                grid = surface(rows)
                cells = []
                for distance in SYMMETRIC:
                    found = grid.get((distance, distance))
                    cells.append("          -" if found is None else f"{found[0] - 0.5:>+11.3f}")
                held = np.array([r["net"][MARKS[-1]] - r["cost"] for r in rows])
                mean, _se, t = score(held)
                tail = f"{mean:>+9.3f}{t:>6.1f}"
                if grid:
                    (bs, bt), (_w, bm, btt, _n) = max(grid.items(), key=lambda kv: kv[1][1])
                    tail += f"{bm:>+9.3f}{btt:>6.1f}{f'{bs:g}/{bt:g}':>12s}"
                print(f"  {arm:10s}{delay:>6d}{len(rows):>7d}" + "".join(cells) + tail)


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "delay":
        delay_sweep()
    else:
        main()
