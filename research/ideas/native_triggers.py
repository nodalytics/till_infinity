"""The fourteen mean-reversion indicators on their own native triggers.

An earlier pass put every indicator on one adaptive footing - z-score its own
output, fade at `abs(z) >= 2`. That was deliberate, to stop a dozen
hand-chosen thresholds becoming a dozen free parameters. But an adaptive
threshold is **not** the rule people actually describe: RSI 30/70 is a fixed
level, and a fixed level and a rolling z disagree whenever the indicator's own
distribution drifts. If an effect survives only one of the two it is fragile,
so both are measured.

Three things this adds beyond the thresholds:

1. **How much of this family is one idea.** RSI, CMO, PSY, Stochastics, CCI,
   Bias, ROC and Keltner Position are all monotone functions of where price
   sits against recent price. The correlation matrix and the count of
   components needed for 90% of variance say how many independent bets are
   really on the table - which decides what multiple-comparison correction
   this study even deserves.
2. **Keltner Channel**, whose bands come from ATR rather than closing
   standard deviation, so one outlier candle does not widen them.
3. **Donchian as a false-breakout fade** - price pokes through the N-bar
   extreme and closes back inside. This is a liquidity-sweep rule, not a
   distance rule, and it is the one construction here that is not a
   restatement of the others.

Fills are next-bar and cost is one median round-trip spread in R, as
everywhere else in this study.

Run:  .venv/bin/python research/ideas/native_triggers.py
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
from nautilus_trader.indicators.trend import AroonOscillator, Bias  # noqa: E402
from nautilus_trader.indicators.volatility import (  # noqa: E402
    DonchianChannel,
    KeltnerChannel,
    KeltnerPosition,
)
from nautilus_trader.persistence.catalog import ParquetDataCatalog  # noqa: E402

CATALOGUE = "/home/ose/till-data/ema-eurusd"
PERIOD = 14
ATR_SPAN = 14
#: Window a percentile trigger is taken over, for the unbounded indicators.
RANK_SPAN = 250

#: name -> (maker, field, buy_below, sell_above, neutral)
#: A percentile trigger is spelled as a string, read against RANK_SPAN bars.
SIGNALS = {
    # Nautilus RSI returns 0-1, NOT 0-100: measured range 0.043 to 0.959. The
    # usual 30/70 would make "below 30" true on every bar and "above 70" true
    # on none, so the crossing can never fire and the rule takes no trades.
    "rsi": (lambda: RelativeStrengthIndex(PERIOD), "value", 0.30, 0.70, 0.50),
    "stochastics": (lambda: Stochastics(PERIOD, 3), "value_k", 20.0, 80.0, 50.0),
    "cci": (lambda: CommodityChannelIndex(PERIOD), "value", -100.0, 100.0, 0.0),
    "chande": (lambda: ChandeMomentumOscillator(PERIOD), "value", -50.0, 50.0, 0.0),
    "psychological": (lambda: PsychologicalLine(PERIOD), "value", 25.0, 75.0, 50.0),
    "rel vol index": (lambda: RelativeVolatilityIndex(PERIOD), "value", 30.0, 70.0, 50.0),
    "rate of change": (lambda: RateOfChange(PERIOD), "value", "p5", "p95", 0.0),
    # Nautilus KeltnerPosition is centred on 0 and measured in k-multiples -
    # range -2.60 to +2.43 - not the 0.0/0.5/1.0 band scale it is usually
    # described with. At k=2 the bands sit at +/-1, so that is the trigger.
    "keltner pos": (lambda: KeltnerPosition(PERIOD, 2.0), "value", -1.0, 1.0, 0.0),
    "aroon": (lambda: AroonOscillator(PERIOD), "value", -90.0, 90.0, 0.0),
    "bias": (lambda: Bias(PERIOD), "value", "p5", "p95", 0.0),
}


def ema(values: np.ndarray, span: int) -> np.ndarray:
    alpha = 2.0 / (span + 1.0)
    out = np.empty_like(values)
    out[0] = values[0]
    for i in range(1, len(values)):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def true_range(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    prev = np.concatenate([[close[0]], close[:-1]])
    return np.maximum(high - low, np.maximum(np.abs(high - prev), np.abs(low - prev)))


def ranked(values: np.ndarray, span: int, pct: float) -> np.ndarray:
    """Trailing percentile of a series, using only bars up to each one."""
    out = np.full(len(values), np.nan)
    for i in range(span, len(values)):
        out[i] = np.percentile(values[i - span : i], pct)
    return out


def score(net: np.ndarray) -> tuple:
    wins, losses = net[net > 0], net[net <= 0]
    mw = wins.mean() if len(wins) else 0.0
    ml = -losses.mean() if len(losses) else 0.0
    needs = ml / (mw + ml) if (mw + ml) > 0 else float("nan")
    se = net.std(ddof=1) / math.sqrt(len(net))
    return (net > 0).mean(), needs, net.mean(), se, net.mean() / se if se > 0 else 0.0


def run(side_at, exit_at, logged, unit, cost, start: int) -> np.ndarray:
    """One fade: `side_at(i)` opens, `exit_at(i, side)` closes, filled next bar."""
    fill = np.concatenate([logged[1:], [np.nan]])
    out = []
    held = None
    for i in range(start, len(logged) - 1):
        if held is not None and exit_at(i, held[0]):
            if np.isfinite(fill[i]):
                out.append(held[0] * (fill[i] - held[1]) / held[2] - held[3])
            held = None
        if held is None:
            side = side_at(i)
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

        seen = {}
        for name, (make, field, _, _, _) in SIGNALS.items():
            one = make()
            got = np.zeros(len(bars))
            for i, bar in enumerate(bars):
                one.handle_bar(bar)
                got[i] = float(getattr(one, field))
            seen[name] = got

        if label == "15m":
            print("\n=== how much of this family is one idea (15m) ===")
            names = list(seen)
            block = np.array([seen[n][RANK_SPAN:] for n in names])
            # Sign-align: an oscillator reading high means stretched up.
            corr = np.corrcoef(block)
            print("    mean |correlation| with the other nine, per signal:")
            for i, n in enumerate(names):
                others = np.delete(np.abs(corr[i]), i)
                print(f"      {n:16s} {others.mean():.3f}   max {others.max():.3f}")
            vals = np.linalg.eigvalsh(np.corrcoef(block))[::-1]
            share = np.cumsum(vals) / vals.sum()
            need = int(np.searchsorted(share, 0.90) + 1)
            print(f"    first component explains {share[0]:.1%} of variance")
            print(f"    components needed for 90%: {need} of {len(names)}")
            print(f"    -> this family is about {need} independent bets, not {len(names)}")

        print(f"\n=== EURUSD {label}: native triggers, next-bar fills ===")
        print(
            f"{'signal':16s}{'exit':7s}{'trades':>8s}{'win':>7s}{'needs':>7s}"
            f"{'net R/t':>9s}{'se':>7s}{'t':>6s}"
        )
        rows = []
        for name, (_, _, buy, sell, neutral) in SIGNALS.items():
            got = seen[name]
            lo = ranked(got, RANK_SPAN, 5.0) if isinstance(buy, str) else np.full(len(got), buy)
            hi = ranked(got, RANK_SPAN, 95.0) if isinstance(sell, str) else np.full(len(got), sell)

            def opens(i, got=got, lo=lo, hi=hi):
                if not np.isfinite(lo[i]) or not np.isfinite(hi[i]):
                    return 0.0
                if got[i] <= lo[i] and got[i - 1] > lo[i - 1]:
                    return 1.0
                if got[i] >= hi[i] and got[i - 1] < hi[i - 1]:
                    return -1.0
                return 0.0

            for target in ("mid", "far"):

                def shuts(i, side, got=got, lo=lo, hi=hi, neutral=neutral, target=target):
                    if target == "mid":
                        return (got[i] >= neutral) if side > 0 else (got[i] <= neutral)
                    edge = hi[i] if side > 0 else lo[i]
                    if not np.isfinite(edge):
                        return False
                    return (got[i] >= edge) if side > 0 else (got[i] <= edge)

                net = run(opens, shuts, logged, unit, cost, RANK_SPAN + ATR_SPAN)
                rows.append((name, target, net))

        # Keltner Channel: fade a close outside the ATR bands.
        kc = KeltnerChannel(PERIOD, 2.0)
        up, dn = np.zeros(len(bars)), np.zeros(len(bars))
        mid_k = np.zeros(len(bars))
        for i, bar in enumerate(bars):
            kc.handle_bar(bar)
            up[i], dn[i], mid_k[i] = float(kc.upper), float(kc.lower), float(kc.middle)
        for target in ("mid", "far"):

            def opens_k(i):
                if close[i] > up[i] and close[i - 1] <= up[i - 1]:
                    return -1.0
                if close[i] < dn[i] and close[i - 1] >= dn[i - 1]:
                    return 1.0
                return 0.0

            def shuts_k(i, side, target=target):
                if target == "mid":
                    return (close[i] >= mid_k[i]) if side > 0 else (close[i] <= mid_k[i])
                return (close[i] >= up[i]) if side > 0 else (close[i] <= dn[i])

            rows.append(
                (
                    "keltner channel",
                    target,
                    run(opens_k, shuts_k, logged, unit, cost, PERIOD + ATR_SPAN),
                )
            )

        # Donchian false breakout: poked the N-bar extreme, closed back inside.
        dc = DonchianChannel(20)
        d_up, d_dn = np.zeros(len(bars)), np.zeros(len(bars))
        for i, bar in enumerate(bars):
            dc.handle_bar(bar)
            d_up[i], d_dn[i] = float(dc.upper), float(dc.lower)
        d_mid = (d_up + d_dn) / 2.0
        for target in ("mid", "far"):

            def opens_d(i):
                if high[i] >= d_up[i - 1] and close[i] < d_up[i - 1]:
                    return -1.0
                if low[i] <= d_dn[i - 1] and close[i] > d_dn[i - 1]:
                    return 1.0
                return 0.0

            def shuts_d(i, side, target=target):
                if target == "mid":
                    return (close[i] >= d_mid[i]) if side > 0 else (close[i] <= d_mid[i])
                return (close[i] >= d_up[i]) if side > 0 else (close[i] <= d_dn[i])

            rows.append(
                ("donchian sweep", target, run(opens_d, shuts_d, logged, unit, cost, 40 + ATR_SPAN))
            )

        ranked_rows = []
        for name, target, net in rows:
            if len(net) < 50:
                ranked_rows.append((0.0, name, target, len(net), None))
            else:
                ranked_rows.append((score(net)[4], name, target, len(net), score(net)))
        for _, name, target, count, stats in sorted(ranked_rows, key=lambda r: -r[0]):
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
