"""Does the character of a return path separate an origin bounce from a break?

What is already settled here, and is not re-tested: price returns to a
displacement origin about 82% of the time, a distance-matched placebo
reproduces that rate (a random walk reads 0.825), so **the return rate is
geometry, not a signal**; and entering at the origin lost on the entry rather
than the target, 62% stopping out inside 7 minutes. See
`fade-to-value-loses-on-the-entry-not-the-target` and
`a-return-rate-is-geometry`.

The new question is narrower and was never asked: among touches that happen,
does *how* price came back - choppy or relentless, quiet or expanding, slow or
V-shaped - tell a bounce from a breakdown? That is a filter study on a fixed
base, so it is judged on lift and against a matched coin.

**One confound has to be defused before any of it means anything.** A filter
that selects a contracting-ATR return is selecting a smaller R *denominator*,
because R is priced in ATR at entry. The same pip move is a larger R when ATR
is small, so "quiet return" can win in R while losing in pips. Every outcome
is therefore reported twice:

* `R` - priced in ATR at entry, the real trading unit.
* `R@imp` - priced in ATR at the *impulse*, held constant across the return,
  so ATR decay cannot move the denominator.

A filter that gains in `R` and not in `R@imp` has found the denominator.

Run:  .venv/bin/python research/ideas/origin_path.py
"""

from __future__ import annotations

import math
import warnings

import numpy as np

warnings.filterwarnings("ignore")

from nautilus_trader.indicators.momentum import PsychologicalLine  # noqa: E402
from nautilus_trader.persistence.catalog import ParquetDataCatalog  # noqa: E402

CATALOGUE = "/home/ose/till-data/ema-eurusd"
#: Same returns, order destroyed. PSY reads close-vs-previous-close, which
#: this shuffle fully randomises (correlation 0.004 against the real PSY).
#: Caveat: it leaves a median gap of 0.71 bar-ranges at each 5m boundary,
#: so a stop-based rule sees discontinuities the real series never has.
SHUFFLED = "/home/ose/till-data/ema-eurusd-shuffled"
PSY_SPAN = 10
ATR_SPAN = 14
IMPULSE_BODY = 1.5
PSY_HOT, PSY_COLD = 80.0, 20.0
#: Bars allowed for the return trip before the origin is abandoned.
PATIENCE = 200
STOP_PAD = 0.25
SEEDS = 8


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
    se = net.std(ddof=1) / math.sqrt(len(net))
    return (net > 0).mean(), needs, net.mean(), se, net.mean() / se if se > 0 else 0.0


def find(open_, high, low, close, atr, psy, cost, body, start):
    """Mark origins, wait for the return, record the path and the outcome."""
    n = len(close)
    out = []
    i = start
    while i < n - 3:
        hot = psy[i] >= PSY_HOT and psy[i - 1] < PSY_HOT
        cold = psy[i] <= PSY_COLD and psy[i - 1] > PSY_COLD
        if not (hot or cold):
            i += 1
            continue
        side = 1.0 if hot else -1.0
        window = range(max(i - PSY_SPAN, start), i + 1)
        if not any(body[k] > IMPULSE_BODY * atr[k] for k in window):
            i += 1
            continue
        # The origin: the last candle against the impulse before it left.
        base = None
        for k in range(i, max(i - PSY_SPAN - 4, start) - 1, -1):
            against = (close[k] < open_[k]) if side > 0 else (close[k] > open_[k])
            if against:
                base = k
                break
        if base is None:
            i += 1
            continue
        zone_hi, zone_lo = high[base], low[base]
        peak = high[i] if side > 0 else low[i]
        atr_imp = atr[i]
        bars_imp = max(i - base, 1)
        if atr_imp <= 0 or not np.isfinite(cost[i]):
            i += 1
            continue

        touched = None
        for j in range(i + 1, min(i + 1 + PATIENCE, n - 2)):
            # Invalidated: a decisive close through the far edge.
            gone = (close[j] < zone_lo) if side > 0 else (close[j] > zone_hi)
            if gone and body[j] > IMPULSE_BODY * atr[j]:
                break
            reached = (low[j] <= zone_hi) if side > 0 else (high[j] >= zone_lo)
            if reached:
                touched = j
                break
        if touched is None:
            i += 1
            continue

        j = touched
        entry = close[j + 1]
        stop = (zone_lo - STOP_PAD * atr[j]) if side > 0 else (zone_hi + STOP_PAD * atr[j])
        risk = abs(entry - stop)
        if risk <= 0:
            i = j + 1
            continue
        got = None
        for m in range(j + 2, min(j + 2 + PATIENCE, n)):
            hit_stop = low[m] <= stop if side > 0 else high[m] >= stop
            hit_peak = high[m] >= peak if side > 0 else low[m] <= peak
            if hit_stop:
                got = (stop - entry) * side
                break
            if hit_peak:
                got = (peak - entry) * side
                break
        if got is None:
            m = min(j + 1 + PATIENCE, n - 1)
            got = (close[m] - entry) * side
        out.append(
            {
                "r": got / atr[j] - cost[j],
                "r_imp": got / atr_imp - cost[j] * atr[j] / atr_imp,
                "pips": got,
                "psy_back": psy[j],
                "atr_ratio": atr[j] / atr_imp,
                "bars_ratio": (j - i) / bars_imp,
                "side": side,
            }
        )
        i = m + 1
    return out


def lift_of(mask: np.ndarray, wins: np.ndarray) -> float:
    return mask[wins].mean() - mask[~wins].mean()


def shifted_null(mask: np.ndarray, wins: np.ndarray, draws: int = 500) -> tuple:
    """Null lift from sliding the labels along the trades, not reshuffling them.

    A circular shift keeps each label sequence's own autocorrelation and each
    outcome's place in time, breaking only the alignment between them. That is
    the right null for "does this path character pick winners": plain
    resampling would also destroy the serial structure and quote a narrower
    spread than the data earns.
    """
    n = len(mask)
    got = []
    rng = np.random.default_rng(90_210)
    for k in rng.integers(n // 20, n - n // 20, size=draws):
        got.append(lift_of(np.roll(mask, int(k)), wins))
    got = np.array(got)
    real = lift_of(mask, wins)
    p = float((np.abs(got) >= abs(real)).mean())
    return real, got.mean(), got.std(), p


FILTERS = {
    "psy not extreme": lambda x: 20.0 < x["psy_back"] < 80.0,
    "psy choppy 40-60": lambda x: 40.0 <= x["psy_back"] <= 60.0,
    "atr decayed <1.0": lambda x: x["atr_ratio"] < 1.0,
    "slow return >2x": lambda x: x["bars_ratio"] > 2.0,
    "v-shape <=1x": lambda x: x["bars_ratio"] <= 1.0,
}


def retests(cat: ParquetDataCatalog, spec: str, cost_rel: float):
    bars = cat.bars(bar_types=[f"EURUSD.MT5-{spec}"])
    if not bars:
        return []
    open_ = np.array([float(b.open) for b in bars])
    high = np.array([float(b.high) for b in bars])
    low = np.array([float(b.low) for b in bars])
    close = np.array([float(b.close) for b in bars])
    atr = ema(true_range(high, low, close), ATR_SPAN)
    unit = atr / close
    cost = np.where(unit > 0, cost_rel / unit, np.inf)
    body = np.abs(close - open_)
    ind = PsychologicalLine(PSY_SPAN)
    psy = np.zeros(len(bars))
    for i, bar in enumerate(bars):
        ind.handle_bar(bar)
        psy[i] = float(ind.value)
    return find(open_, high, low, close, atr, psy, cost, body, ATR_SPAN + PSY_SPAN + 2)


def report(rows, label: str, arm: str) -> None:
    if len(rows) < 60:
        print(f"{label:6s}{arm:10s}{len(rows):>8d}   too few retests")
        return
    r = np.array([t["r"] for t in rows])
    wins = r > 0
    _, _, mean, se, t = score(r)
    print(
        f"{label:6s}{arm:10s}{len(rows):>8d}{'base':24s}"
        f"{mean:>+9.3f}{se:>7.3f}{t:>6.1f}"
    )
    for name, keep in FILTERS.items():
        mask = np.array([bool(keep(x)) for x in rows])
        if mask.sum() < 30 or (~mask).sum() < 30:
            print(f"{label:6s}{arm:10s}{'':>8s}{name:24s}   too few kept")
            continue
        real, null_mean, null_sd, p = shifted_null(mask, wins)
        _, _, mean, se, t = score(r[mask])
        print(
            f"{label:6s}{arm:10s}{'':>8s}{name:24s}"
            f"{mean:>+9.3f}{se:>7.3f}{t:>6.1f}"
            f"{real:>+8.3f}{null_sd:>7.3f}{p:>7.3f}"
        )


def main() -> None:
    cat = ParquetDataCatalog(CATALOGUE)
    quotes = cat.quote_ticks(instrument_ids=["EUR/USD.MT5"])
    rel = np.array(
        [
            (float(q.ask_price) - float(q.bid_price))
            / ((float(q.ask_price) + float(q.bid_price)) / 2.0)
            for q in quotes[:20_000]
        ]
    )
    cost_rel = float(np.median(rel[rel > 0]))
    shuffled = ParquetDataCatalog(SHUFFLED)

    print(
        "\n########## origin retests across four clocks, with controls ##########\n"
        "lift null: 500 circular shifts of the labels along the trades\n"
    )
    print(
        f"{'clock':6s}{'arm':10s}{'n':>8s}{'filter':24s}"
        f"{'R/t':>9s}{'se':>7s}{'t':>6s}{'lift':>8s}{'nullSD':>7s}{'p':>7s}"
    )
    for spec, label in (
        ("5-MINUTE-LAST-EXTERNAL", "5m"),
        ("15-MINUTE-LAST-EXTERNAL", "15m"),
        ("1-HOUR-LAST-EXTERNAL", "1h"),
        ("4-HOUR-LAST-EXTERNAL", "4h"),
    ):
        report(retests(cat, spec, cost_rel), label, "real")
        report(retests(shuffled, spec, cost_rel), label, "shuffled")
        print()


if __name__ == "__main__":
    main()
