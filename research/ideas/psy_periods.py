"""PSY from 8 bars to 500, and whether its span or its bar count matters.

Two questions in one sweep.

**Is the period dependence smooth?** A real parameter dependence has a
direction and neighbouring settings agree. A spiky surface whose best cell
moves when the clock changes is a search finding the best noise.

**Is PSY a bar-count statistic or a wall-clock one?** PSY(48) on 15m bars and
PSY(12) on 1h bars both span twelve hours. If the 15m and 1h results disagree
because the clock differs, span-matched pairs should still disagree; if they
disagree because the *span* differs, span-matched pairs should agree. The
pairs are marked in the output.

**The threshold has to float.** PSY is a mean of Bernoulli draws, so its
spread narrows as the square root of the period: a fixed 25/75 trigger that
fires often at period 10 fires never at period 500, and a collapsing trade
count would masquerade as a period effect. Every period therefore triggers on
its own trailing 10th and 90th percentile, which keeps the firing rate roughly
constant and isolates the period from the threshold. The fixed-threshold count
is printed beside it to show how fast that collapse happens.

Run:  .venv/bin/python research/ideas/psy_periods.py
"""

from __future__ import annotations

import math
import warnings

import numpy as np

warnings.filterwarnings("ignore")

from nautilus_trader.indicators.momentum import PsychologicalLine  # noqa: E402
from nautilus_trader.persistence.catalog import ParquetDataCatalog  # noqa: E402

CATALOGUE = "/home/ose/till-data/ema-eurusd"
ATR_SPAN = 14
PERIODS = (8, 10, 12, 20, 30, 48, 50, 100, 200, 500)
#: Bars the floating trigger is measured over.
RANK_SPAN = 1_000
LOW_PCT, HIGH_PCT = 10.0, 90.0

#: (clock, period) pairs spanning the same wall-clock time.
SPAN_TWINS = {("15m", 48): "= 1h PSY(12), 12h", ("1h", 12): "= 15m PSY(48), 12h"}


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


def trailing_pct(values: np.ndarray, span: int, pct: float) -> np.ndarray:
    out = np.full(len(values), np.nan)
    for i in range(span, len(values), 5):
        edge = np.percentile(values[i - span : i], pct)
        out[i : min(i + 5, len(values))] = edge
    return out


def score(net: np.ndarray) -> tuple:
    wins, losses = net[net > 0], net[net <= 0]
    mw = wins.mean() if len(wins) else 0.0
    ml = -losses.mean() if len(losses) else 0.0
    needs = ml / (mw + ml) if (mw + ml) > 0 else float("nan")
    se = net.std(ddof=1) / math.sqrt(len(net))
    return (net > 0).mean(), needs, net.mean(), se, net.mean() / se if se > 0 else 0.0


def fade(psy, lo, hi, logged, unit, cost, start):
    """Fade a PSY extreme, exit when it returns to 50, next-bar fill."""
    fill = np.concatenate([logged[1:], [np.nan]])
    out, held = [], None
    for i in range(start, len(logged) - 1):
        if held is not None:
            back = (psy[i] >= 50.0) if held[0] > 0 else (psy[i] <= 50.0)
            if back:
                if np.isfinite(fill[i]):
                    out.append(held[0] * (fill[i] - held[1]) / held[2] - held[3])
                held = None
        if held is None and np.isfinite(lo[i]) and np.isfinite(hi[i]):
            side = 0.0
            if psy[i] <= lo[i] and psy[i - 1] > lo[i - 1]:
                side = 1.0
            elif psy[i] >= hi[i] and psy[i - 1] < hi[i - 1]:
                side = -1.0
            if side and unit[i] > 0 and np.isfinite(cost[i]) and np.isfinite(fill[i]):
                held = (side, fill[i], unit[i], cost[i])
    return np.array(out)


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

    for spec, label in (("15-MINUTE-LAST-EXTERNAL", "15m"), ("1-HOUR-LAST-EXTERNAL", "1h")):
        bars = cat.bars(bar_types=[f"EURUSD.MT5-{spec}"])
        high = np.array([float(b.high) for b in bars])
        low = np.array([float(b.low) for b in bars])
        close = np.array([float(b.close) for b in bars])
        logged = np.log(close)
        atr = ema(true_range(high, low, close), ATR_SPAN)
        unit = atr / close
        cost = np.where(unit > 0, cost_rel / unit, np.inf)

        print(f"\n########## EURUSD {label}: PSY period sweep, floating 10/90 trigger ##########")
        print(
            f"{'period':>7s}{'fixed 25/75':>13s}{'trades':>8s}{'win':>7s}{'needs':>7s}"
            f"{'net R/t':>9s}{'se':>7s}{'t':>6s}   note"
        )
        for period in PERIODS:
            if period >= len(bars) // 4:
                continue
            ind = PsychologicalLine(period)
            psy = np.zeros(len(bars))
            for i, bar in enumerate(bars):
                ind.handle_bar(bar)
                psy[i] = float(ind.value)
            start = RANK_SPAN + period + ATR_SPAN + 2
            live = psy[start:]
            fixed_rate = float(((live <= 25.0) | (live >= 75.0)).mean())
            lo = trailing_pct(psy, RANK_SPAN, LOW_PCT)
            hi = trailing_pct(psy, RANK_SPAN, HIGH_PCT)
            net = fade(psy, lo, hi, logged, unit, cost, start)
            note = SPAN_TWINS.get((label, period), "")
            if len(net) < 50:
                print(f"{period:>7d}{fixed_rate:>13.4f}{len(net):>8d}   too few   {note}")
                continue
            win, needs, mean, se, t = score(net)
            print(
                f"{period:>7d}{fixed_rate:>13.4f}{len(net):>8d}{win:>7.3f}{needs:>7.3f}"
                f"{mean:>+9.3f}{se:>7.3f}{t:>6.1f}   {note}"
            )


if __name__ == "__main__":
    main()
