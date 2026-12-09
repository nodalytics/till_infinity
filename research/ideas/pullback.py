"""PSY exhaustion as a trend pullback, against the same rule run counter-trend.

The fade studies in `../docs/mean-reversion-eurusd.md` bet against the move.
This bets *with* a macro trend and uses PSY only to time a counter-trend dip
running out of bars. The claim attached to it is not a higher hit rate but a
larger reward-to-risk, so a stop and a target are mandatory here - a rule
judged on R per trade with no stop cannot be checked for R:R at all.

**The control is the same rule with the macro filter flipped.** `with trend`
and `against trend` share every other condition - the exhaustion, the value
zone, the impulse candle, the stop, the target - so the difference between
them is the macro direction and nothing else. `no filter` drops the macro
condition entirely, and `coin` enters at random on the same bars at a matched
rate. If `with trend` does not beat `against trend`, the macro anchor carries
no information whatever the two absolute numbers look like.

**Intrabar ambiguity is resolved against the trade.** When a bar's range
spans both the stop and the target, the stop is taken, because bar data
cannot say which came first and the optimistic reading is how a backtest
invents an edge.

Entries are filled at the **next** bar's close: the impulse candle that
triggers the rule is an input to the decision, so it cannot also be the fill.

Run:  .venv/bin/python research/ideas/pullback.py
"""

from __future__ import annotations

import math
import warnings

import numpy as np

warnings.filterwarnings("ignore")

from nautilus_trader.indicators.momentum import PsychologicalLine  # noqa: E402
from nautilus_trader.indicators.volatility import KeltnerPosition  # noqa: E402
from nautilus_trader.persistence.catalog import ParquetDataCatalog  # noqa: E402

CATALOGUE = "/home/ose/till-data/ema-eurusd"
PSY_SPAN = 12
ATR_SPAN = 14
FAST, SLOW = 50, 200
IMPULSE = 1.2
STOP_ATR = 1.0
TARGET_ATR = 2.0
MOST_BARS = 96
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
    return (net > 0).mean(), mw, ml, needs, net.mean(), se, net.mean() / se if se > 0 else 0.0


def walk(opens, high, low, close, atr, cost, start: int) -> np.ndarray:
    """Enter per `opens(i)`, fill next close, exit on stop, target or time."""
    out = []
    i = start
    n = len(close)
    while i < n - 2:
        side = opens(i)
        if not side or atr[i] <= 0 or not np.isfinite(cost[i]):
            i += 1
            continue
        entry = close[i + 1]
        unit = atr[i]
        stop = entry - side * STOP_ATR * unit
        target = entry + side * TARGET_ATR * unit
        got = None
        for j in range(i + 2, min(i + 2 + MOST_BARS, n)):
            hit_stop = low[j] <= stop if side > 0 else high[j] >= stop
            hit_target = high[j] >= target if side > 0 else low[j] <= target
            if hit_stop:
                # Both in one bar: take the stop. Bars cannot order them.
                got = -STOP_ATR
                break
            if hit_target:
                got = TARGET_ATR
                break
        if got is None:
            j = min(i + 1 + MOST_BARS, n - 1)
            got = side * (close[j] - entry) / unit
        out.append(got - cost[i])
        i = j + 1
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

    for spec, label in (
        ("15-MINUTE-LAST-EXTERNAL", "15m"),
        ("1-HOUR-LAST-EXTERNAL", "1h"),
        ("4-HOUR-LAST-EXTERNAL", "4h"),
    ):
        bars = cat.bars(bar_types=[f"EURUSD.MT5-{spec}"])
        open_ = np.array([float(b.open) for b in bars])
        high = np.array([float(b.high) for b in bars])
        low = np.array([float(b.low) for b in bars])
        close = np.array([float(b.close) for b in bars])
        atr = ema(true_range(high, low, close), ATR_SPAN)
        unit = atr / close
        cost = np.where(unit > 0, cost_rel / unit, np.inf)
        fast, slow = ema(close, FAST), ema(close, SLOW)

        psy_ind, kp_ind = PsychologicalLine(PSY_SPAN), KeltnerPosition(ATR_SPAN, 2.0)
        psy, kpos = np.zeros(len(bars)), np.zeros(len(bars))
        for i, bar in enumerate(bars):
            psy_ind.handle_bar(bar)
            kp_ind.handle_bar(bar)
            psy[i] = float(psy_ind.value)
            kpos[i] = float(kp_ind.value)

        body = np.abs(close - open_)
        green = close > open_
        big = body > IMPULSE * atr
        up_trend = (close > slow) & (fast > slow)
        dn_trend = (close < slow) & (fast < slow)
        # Value zone: price back at or under the fast average.
        at_value_lo = (close <= fast) | (kpos <= 0.1)
        at_value_hi = (close >= fast) | (kpos >= -0.1)

        long_setup = (psy <= 25.0) & at_value_lo & green & big
        short_setup = (psy >= 75.0) & at_value_hi & (~green) & big

        ARMS = {
            "with trend": lambda i: (
                1.0
                if (up_trend[i] and long_setup[i])
                else -1.0
                if (dn_trend[i] and short_setup[i])
                else 0.0
            ),
            "against trend": lambda i: (
                1.0
                if (dn_trend[i] and long_setup[i])
                else -1.0
                if (up_trend[i] and short_setup[i])
                else 0.0
            ),
            "no filter": lambda i: 1.0 if long_setup[i] else -1.0 if short_setup[i] else 0.0,
        }

        start = SLOW + PSY_SPAN + 2
        print(
            f"\n########## EURUSD {label}: PSY pullback, stop {STOP_ATR} ATR, target {TARGET_ATR} ATR ##########"
        )
        print(
            f"{'arm':16s}{'trades':>8s}{'win':>7s}{'meanW':>8s}{'meanL':>8s}"
            f"{'R:R':>6s}{'needs':>7s}{'net R/t':>9s}{'se':>7s}{'t':>6s}"
        )
        counts = {}
        for name, opens in ARMS.items():
            net = walk(opens, high, low, close, atr, cost, start)
            counts[name] = len(net)
            if len(net) < 30:
                print(f"{name:16s}{len(net):>8d}   too few")
                continue
            win, mw, ml, needs, mean, se, t = score(net)
            print(
                f"{name:16s}{len(net):>8d}{win:>7.3f}{mw:>+8.3f}{-ml:>+8.3f}"
                f"{(mw / ml if ml > 0 else float('nan')):>6.2f}{needs:>7.3f}"
                f"{mean:>+9.3f}{se:>7.3f}{t:>6.1f}"
            )

        # A coin on the same bars, at the matched rate of the trend arm.
        want = counts.get("with trend", 0)
        if want >= 30:
            rate = want / max(len(close) - start, 1)
            coins = []
            for s in range(SEEDS):
                rng = np.random.default_rng(777_000 + s)
                draw = rng.random(len(close))
                sign = np.where(rng.random(len(close)) < 0.5, 1.0, -1.0)
                net = walk(
                    lambda i: sign[i] if draw[i] < rate else 0.0,
                    high,
                    low,
                    close,
                    atr,
                    cost,
                    start,
                )
                if len(net) >= 30:
                    coins.append(net.mean())
            print(
                f"{'coin':16s}{'':>8s}{'':>7s}{'':>8s}{'':>8s}{'':>6s}{'':>7s}"
                f"{np.mean(coins):>+9.3f}{np.std(coins):>7.3f}"
                f"  ({len(coins)} seeds, matched rate)"
            )


if __name__ == "__main__":
    main()
