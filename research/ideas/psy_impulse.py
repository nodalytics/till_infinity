"""PSY's blindness to candle size, filtered and fixed at source.

PSY counts up-bars and ignores how big they were, so twelve two-pip bars and
twelve fifty-pip bars read identically. The correlation matrix in
`native_triggers.py` shows this is exactly why PSY is the **most independent**
signal of the fourteen - mean absolute correlation 0.624 against 0.818 for RSI
- and it is also the worst performer. So the magnitude blindness is the right
thing to attack.

Two different ways to attack it, which this script separates because they are
not the same claim:

* **Filters** keep PSY and discard its weak signals (ATR expansion, a band
  pierce, a climax bar). A filter can only ever trade less.
* **A repaired signal** replaces the count with a size-weighted version, so
  nothing is discarded and the signal itself carries magnitude. If the
  weighted form works where the filtered form does not, the flaw was in the
  statistic rather than in the sample.

Two controls, because a filter study without them measures nothing:

* **A matched coin.** Random refusal at the same keep rate, eight seeds. A
  filter must beat the coin's spread, not zero.
* **Trade reduction against edge gain.** `keep_win` and `keep_lose`
  separately: a filter that keeps 60% of everything has selected nothing,
  however much its mean improves. `lift = keep_win - keep_lose` is the part
  that cannot be bought by trading less.

**A wick-rejection condition is partly definitional.** "Range > 1.8x ATR and
the close off the extreme" selects bars where price has *already* come back,
and short-horizon reversion is mechanically related to that shape. The entry
is still filled on the next bar, so there is no lookahead, but the effect it
measures is not independent of the condition that selected it. Treat a win
there as a shape identity until a twin on re-hung bars says otherwise.

Run:  .venv/bin/python research/ideas/psy_impulse.py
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
SLOW_ATR = 50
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


def sma(values: np.ndarray, span: int) -> np.ndarray:
    out = np.full(len(values), np.nan)
    csum = np.concatenate([[0.0], np.cumsum(values)])
    for i in range(span - 1, len(values)):
        out[i] = (csum[i + 1] - csum[i - span + 1]) / span
    return out


def weighted_psy(open_, close, high, low, span: int) -> np.ndarray:
    """PSY with each bar weighted by its range instead of counted as 1.

    The repair at source: the share of *range* that came from up-bars, rather
    than the share of bars that were up. Twelve tiny green bars now read near
    50 rather than 100, because they carry almost no range between them.
    """
    rng = np.maximum(high - low, 1e-12)
    up = np.where(close > open_, rng, 0.0)
    out = np.full(len(close), np.nan)
    cu = np.concatenate([[0.0], np.cumsum(up)])
    cr = np.concatenate([[0.0], np.cumsum(rng)])
    for i in range(span - 1, len(close)):
        lo = i - span + 1
        total = cr[i + 1] - cr[lo]
        out[i] = 100.0 * (cu[i + 1] - cu[lo]) / total if total > 0 else 50.0
    return out


def score(net: np.ndarray) -> tuple:
    wins, losses = net[net > 0], net[net <= 0]
    mw = wins.mean() if len(wins) else 0.0
    ml = -losses.mean() if len(losses) else 0.0
    needs = ml / (mw + ml) if (mw + ml) > 0 else float("nan")
    se = net.std(ddof=1) / math.sqrt(len(net))
    return (net > 0).mean(), needs, net.mean(), se, net.mean() / se if se > 0 else 0.0


def base_trades(psy, open_, high, low, close, logged, unit, cost, start, delay=1):
    """PSY's own native trigger, exit when PSY returns to 50, next-bar fill."""
    fill = np.concatenate([logged[delay:], np.full(delay, np.nan)])
    out, held = [], None
    for i in range(start, len(close) - delay):
        if held is not None:
            back = (psy[i] >= 50.0) if held["side"] > 0 else (psy[i] <= 50.0)
            if back:
                if np.isfinite(fill[i]):
                    held["r"] = (
                        held["side"] * (fill[i] - held["entry"]) / held["unit"] - held["cost"]
                    )
                    out.append(held)
                held = None
        if held is None:
            side = 0.0
            if psy[i] <= 25.0 and psy[i - 1] > 25.0:
                side = 1.0
            elif psy[i] >= 75.0 and psy[i - 1] < 75.0:
                side = -1.0
            if side and unit[i] > 0 and np.isfinite(cost[i]) and np.isfinite(fill[i]):
                held = {
                    "side": side,
                    "entry": fill[i],
                    "unit": unit[i],
                    "cost": cost[i],
                    "at": i,
                }
    return out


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
        open_ = np.array([float(b.open) for b in bars])
        high = np.array([float(b.high) for b in bars])
        low = np.array([float(b.low) for b in bars])
        close = np.array([float(b.close) for b in bars])
        logged = np.log(close)
        tr = true_range(high, low, close)
        atr = ema(tr, ATR_SPAN)
        slow = sma(atr, SLOW_ATR)
        unit = atr / close
        cost = np.where(unit > 0, cost_rel / unit, np.inf)

        psy_ind = PsychologicalLine(PSY_SPAN)
        kp_ind = KeltnerPosition(ATR_SPAN, 2.0)
        psy = np.zeros(len(bars))
        kpos = np.zeros(len(bars))
        for i, bar in enumerate(bars):
            psy_ind.handle_bar(bar)
            kp_ind.handle_bar(bar)
            psy[i] = float(psy_ind.value)
            kpos[i] = float(kp_ind.value)

        wpsy = weighted_psy(open_, close, high, low, PSY_SPAN)
        body = np.abs(close - open_)
        rng = high - low
        # Close in the upper/lower third of its own range.
        where_in = np.where(rng > 0, (close - low) / np.maximum(rng, 1e-12), 0.5)

        start = SLOW_ATR + PSY_SPAN + 2
        rows = base_trades(psy, open_, high, low, close, logged, unit, cost, start)
        if len(rows) < 50:
            print(f"\n{label}: only {len(rows)} base trades")
            continue

        net_all = np.array([t["r"] for t in rows])
        print(f"\n########## EURUSD {label}: PSY + volatility / impulse ##########")
        print(
            f"base: {len(rows)} trades, {net_all.mean():+.3f} R/trade, win {(net_all > 0).mean():.3f}"
        )
        print(
            f"\n{'filter':24s}{'kept':>6s}{'keepW':>7s}{'keepL':>7s}{'lift':>7s}"
            f"{'net R/t':>9s}{'t':>6s}{'coin R/t (8 seeds)':>24s}"
        )

        FILTERS = {
            "atr expanding": lambda t: atr[t["at"]] > slow[t["at"]],
            "band pierce": lambda t: (
                kpos[t["at"]] >= 1.0 if t["side"] < 0 else kpos[t["at"]] <= -1.0
            ),
            "climax range 1.8x": lambda t: rng[t["at"]] > 1.8 * atr[t["at"]],
            "climax + wick reject": lambda t: (
                rng[t["at"]] > 1.8 * atr[t["at"]]
                and (where_in[t["at"]] < 0.67 if t["side"] < 0 else where_in[t["at"]] > 0.33)
            ),
            "impulse body 1.2x": lambda t: body[t["at"]] > 1.2 * atr[t["at"]],
            "atr exp + band pierce": lambda t: (
                atr[t["at"]] > slow[t["at"]]
                and (kpos[t["at"]] >= 1.0 if t["side"] < 0 else kpos[t["at"]] <= -1.0)
            ),
            "weighted psy agrees": lambda t: (
                wpsy[t["at"]] >= 70.0 if t["side"] < 0 else wpsy[t["at"]] <= 30.0
            ),
        }
        wins_all = net_all > 0
        rng_seed = np.random.default_rng(20261209)
        for name, keep in FILTERS.items():
            mask = np.array([bool(keep(t)) for t in rows])
            if mask.sum() < 50:
                print(f"{name:24s}{mask.mean():>6.2f}   too few kept ({int(mask.sum())})")
                continue
            kept = net_all[mask]
            kw = mask[wins_all].mean()
            kl = mask[~wins_all].mean()
            _, _, mean, se, t = score(kept)
            coins = []
            for s in range(SEEDS):
                pick = np.random.default_rng(20261209 + s).random(len(net_all)) < mask.mean()
                if pick.sum() >= 50:
                    coins.append(net_all[pick].mean())
            print(
                f"{name:24s}{mask.mean():>6.2f}{kw:>7.3f}{kl:>7.3f}{kw - kl:>+7.3f}"
                f"{mean:>+9.3f}{t:>6.1f}"
                f"{np.mean(coins):>+14.3f} sd {np.std(coins):>5.3f}"
            )
        del rng_seed

        # The repair at source: trade the weighted statistic instead.
        print(
            f"\n{'signal':24s}{'trades':>8s}{'win':>7s}{'needs':>7s}{'net R/t':>9s}{'se':>7s}{'t':>6s}"
        )
        for name, series in (("psy (count)", psy), ("psy (range-weighted)", wpsy)):
            got = base_trades(series, open_, high, low, close, logged, unit, cost, start)
            if len(got) < 50:
                print(f"{name:24s}{len(got):>8d}   too few")
                continue
            net = np.array([t["r"] for t in got])
            win, needs, mean, se, t = score(net)
            print(
                f"{name:24s}{len(net):>8d}{win:>7.3f}{needs:>7.3f}{mean:>+9.3f}{se:>7.3f}{t:>6.1f}"
            )


if __name__ == "__main__":
    main()
