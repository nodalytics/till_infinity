"""Every Nautilus oscillator as a fade, on one comparable footing.

Each indicator produces a scalar on its own scale - RSI runs 0-100, CCI is
unbounded, Bias is a ratio - so a per-indicator threshold would be a dozen
free parameters and the sweep would find the best noise. Instead **each
indicator's own output is z-scored over a trailing window** and faded at the
same `abs(z) >= 2`, which is the identical rule already measured on Bollinger
in `../docs/mean-reversion-eurusd.md`. Only the signal changes.

Held fixed, because they are where the earlier results actually moved:

* **next-bar fills** - a decision on bar `i` is filled at `i+1`'s close.
  Filling at the deciding close was two thirds of the apparent 5m edge.
* **cost** - one median round-trip spread per trade, in R.
* **both targets** - exit at fair value (`mid`) and at the opposite band
  (`far`). `far` beat `mid` on every clock for the bands.

Volume indicators are **excluded, not untested**: this feed has no DOM and
`real_volume` is 0, so `OnBalanceVolume`, `Pressure`, `KlingerVolumeOscillator`
and VWAP would be reading tick arrival counts rather than flow.

Run:  .venv/bin/python research/ideas/oscillators.py
"""

from __future__ import annotations

import math
import warnings

import numpy as np

warnings.filterwarnings("ignore")

from nautilus_trader.indicators.momentum import (  # noqa: E402
    ChandeMomentumOscillator,
    CommodityChannelIndex,
    PsychologicalLine,
    RateOfChange,
    RelativeStrengthIndex,
    RelativeVolatilityIndex,
    Stochastics,
)
from nautilus_trader.indicators.trend import (  # noqa: E402
    AroonOscillator,
    Bias,
    LinearRegression,
)
from nautilus_trader.indicators.volatility import (  # noqa: E402
    KeltnerPosition,
    VerticalHorizontalFilter,
)
from nautilus_trader.persistence.catalog import ParquetDataCatalog  # noqa: E402

CATALOGUE = "/home/ose/till-data/ema-eurusd"
PERIOD = 14
#: Window the indicator's own output is standardised over.
ZED_SPAN = 100
ZED_K = 2.0
ATR_SPAN = 14

MAKERS = {
    "rsi": (lambda: RelativeStrengthIndex(PERIOD), "value"),
    "stochastics": (lambda: Stochastics(PERIOD, 3), "value_k"),
    "cci": (lambda: CommodityChannelIndex(PERIOD), "value"),
    "chande": (lambda: ChandeMomentumOscillator(PERIOD), "value"),
    "psychological": (lambda: PsychologicalLine(PERIOD), "value"),
    "rel vol index": (lambda: RelativeVolatilityIndex(PERIOD), "value"),
    "rate of change": (lambda: RateOfChange(PERIOD), "value"),
    "keltner pos": (lambda: KeltnerPosition(PERIOD, 2.0), "value"),
    "aroon": (lambda: AroonOscillator(PERIOD), "value"),
    "bias": (lambda: Bias(PERIOD), "value"),
    "linear reg cfo": (lambda: LinearRegression(PERIOD), "cfo"),
    "vhf": (lambda: VerticalHorizontalFilter(PERIOD), "value"),
}


def ema(values: np.ndarray, span: int) -> np.ndarray:
    alpha = 2.0 / (span + 1.0)
    out = np.empty_like(values)
    out[0] = values[0]
    for i in range(1, len(values)):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def zed_of(values: np.ndarray, span: int) -> np.ndarray:
    """Trailing z of a series, using only bars up to and including each one."""
    out = np.zeros(len(values))
    csum = np.concatenate([[0.0], np.cumsum(values)])
    csq = np.concatenate([[0.0], np.cumsum(values * values)])
    for i in range(span - 1, len(values)):
        lo = i - span + 1
        m = (csum[i + 1] - csum[lo]) / span
        var = max((csq[i + 1] - csq[lo]) / span - m * m, 0.0)
        sd = math.sqrt(var)
        out[i] = (values[i] - m) / sd if sd > 0 else 0.0
    return out


def fade(zed: np.ndarray, logged: np.ndarray, unit: np.ndarray, cost: np.ndarray, far: bool):
    """The same fade as the bands, with a next-bar fill."""
    target = ZED_K if far else 0.0
    fill = np.concatenate([logged[1:], [np.nan]])
    out = []
    held = None
    for i in range(ZED_SPAN, len(zed) - 1):
        if not np.isfinite(zed[i]) or zed[i] == 0.0:
            continue
        if held is not None:
            here = held[0] * zed[i]
            if here >= target or here <= -2.0 * ZED_K:
                if np.isfinite(fill[i]):
                    out.append(held[0] * (fill[i] - held[1]) / held[2] - held[3])
                held = None
        if held is None and abs(zed[i]) >= ZED_K and abs(zed[i - 1]) < ZED_K:
            if unit[i] <= 0 or not np.isfinite(cost[i]) or not np.isfinite(fill[i]):
                continue
            held = (-1.0 if zed[i] > 0 else 1.0, fill[i], unit[i], cost[i])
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
    typical = float(np.median(rel[rel > 0]))

    for spec, label in (("15-MINUTE-LAST-EXTERNAL", "15m"), ("1-HOUR-LAST-EXTERNAL", "1h")):
        bars = cat.bars(bar_types=[f"EURUSD.MT5-{spec}"])
        high = np.array([float(b.high) for b in bars])
        low = np.array([float(b.low) for b in bars])
        close = np.array([float(b.close) for b in bars])
        logged = np.log(close)
        prev = np.concatenate([[close[0]], close[:-1]])
        tr = np.maximum(high - low, np.maximum(np.abs(high - prev), np.abs(low - prev)))
        atr = ema(tr, ATR_SPAN)
        unit = atr / close
        cost = np.where(unit > 0, typical / unit, np.inf)

        print(f"\n########## EURUSD {label}: oscillator fades, next-bar fills ##########")
        print(
            f"{'signal':16s}{'target':7s}{'trades':>8s}{'win':>7s}{'needs':>7s}"
            f"{'net R/t':>9s}{'se':>7s}{'t':>6s}"
        )
        rows = []
        for name, (make, field) in MAKERS.items():
            one = make()
            seen = np.zeros(len(bars))
            for i, bar in enumerate(bars):
                one.handle_bar(bar)
                seen[i] = float(getattr(one, field))
            zed = zed_of(seen, ZED_SPAN)
            for far in (False, True):
                got = fade(zed, logged, unit, cost, far)
                if len(got) < 50:
                    rows.append((0.0, name, "far" if far else "mid", len(got), None))
                    continue
                wins, losses = got[got > 0], got[got <= 0]
                mw = wins.mean() if len(wins) else 0.0
                ml = -losses.mean() if len(losses) else 0.0
                needs = ml / (mw + ml) if (mw + ml) > 0 else float("nan")
                se = got.std(ddof=1) / math.sqrt(len(got))
                t = got.mean() / se if se > 0 else 0.0
                rows.append(
                    (
                        t,
                        name,
                        "far" if far else "mid",
                        len(got),
                        ((got > 0).mean(), needs, got.mean(), se, t),
                    )
                )
        for _, name, target, count, stats in sorted(rows, key=lambda r: -r[0]):
            if stats is None:
                print(f"{name:16s}{target:7s}{count:>8d}   too few")
                continue
            win, needs, mean, se, t = stats
            print(
                f"{name:16s}{target:7s}{count:>8d}{win:>7.3f}{needs:>7.3f}"
                f"{mean:>+9.3f}{se:>7.3f}{t:>6.1f}"
            )


if __name__ == "__main__":
    main()
