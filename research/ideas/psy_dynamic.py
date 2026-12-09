"""Five dynamic forms of PSY, and PSY as a conditioner rather than a trigger.

What the earlier work established, and why these five and not others:

* PSY is the **most independent** of the fourteen mean-reversion indicators
  (mean absolute correlation 0.624 against 0.818 for RSI), because it is the
  only one that discards magnitude. That makes it the best candidate in the
  family for *conditioning* another rule rather than firing its own.
* Its one strong showing anywhere was as a **path descriptor** - classifying
  how price returned to a displacement origin, lift +0.152 - not as a signal.
* Repairing its magnitude blindness at source changed nothing. But magnitude
  is not the only thing it throws away: **PSY ignores order.** Six green bars
  then six red reads 50%, and perfect alternation also reads 50%. Run
  structure is the other discarded dimension, and it is untested.
* Above period 30 the conventional 25/75 trigger fires on under 0.3% of bars
  and above 100 on none at all, because PSY is a mean of Bernoulli draws whose
  spread narrows as the square root of the period.

The forms:

1. **`psy z`** - PSY against its own exact null. Under a driftless walk the
   up-count is Binomial(n, 1/2), so `z = (PSY/100 - 1/2) / sqrt(1/(4n))` is
   comparable across every period and gives a principled threshold where
   25/75 breaks. This is the right repair for the collapse above.
2. **`fast - slow`** - PSY(10) minus PSY(100): short-run one-sidedness inside
   long-run balance, which neither period sees alone.
3. **`psy velocity`** - how fast PSY got where it is. Reaching 80% in three
   bars is a different event from reaching it in twenty, and PSY's level
   cannot tell them apart.
4. **`longest run`** - the order information PSY discards, scored against the
   run length a fair coin would give in the same window.
5. **`current run`** - consecutive same-coloured bars right now.

Each is faded on its own trailing 10th/90th percentile, so no form gets a
threshold advantage over another. Then the one use the evidence actually
supports: PSY as a **state** that conditions a Bollinger fade, judged on lift
against a matched coin.

Run:  .venv/bin/python research/ideas/psy_dynamic.py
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
FAST_PSY, SLOW_PSY = 10, 100
RUN_SPAN = 20
RANK_SPAN = 1_000
BAND_SPAN, BAND_K = 20, 2.0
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


def rolling(values: np.ndarray, span: int):
    mean = np.full(len(values), np.nan)
    sd = np.full(len(values), np.nan)
    csum = np.concatenate([[0.0], np.cumsum(values)])
    csq = np.concatenate([[0.0], np.cumsum(values * values)])
    for i in range(span - 1, len(values)):
        lo = i - span + 1
        m = (csum[i + 1] - csum[lo]) / span
        mean[i] = m
        sd[i] = math.sqrt(max((csq[i + 1] - csq[lo]) / span - m * m, 0.0))
    return mean, sd


def trailing_pct(values: np.ndarray, span: int, pct: float) -> np.ndarray:
    out = np.full(len(values), np.nan)
    ok = np.isfinite(values)
    for i in range(span, len(values), 5):
        seen = values[i - span : i][ok[i - span : i]]
        if len(seen) > span // 4:
            out[i : min(i + 5, len(values))] = np.percentile(seen, pct)
    return out


def runs(green: np.ndarray, span: int):
    """Current same-colour run, and the longest run in a trailing window."""
    cur = np.zeros(len(green))
    for i in range(1, len(green)):
        cur[i] = cur[i - 1] + 1 if green[i] == green[i - 1] else 1.0
    longest = np.full(len(green), np.nan)
    for i in range(span, len(green)):
        longest[i] = cur[i - span + 1 : i + 1].max()
    # A fair coin's longest run in `span` bars is about log2(span).
    return cur, longest - math.log2(span)


def score(net: np.ndarray) -> tuple:
    wins, losses = net[net > 0], net[net <= 0]
    mw = wins.mean() if len(wins) else 0.0
    ml = -losses.mean() if len(losses) else 0.0
    needs = ml / (mw + ml) if (mw + ml) > 0 else float("nan")
    se = net.std(ddof=1) / math.sqrt(len(net))
    return (net > 0).mean(), needs, net.mean(), se, net.mean() / se if se > 0 else 0.0


def fade(signal, lo, hi, mid_at, logged, unit, cost, start):
    """Fade a high reading, exit when the signal crosses back to neutral."""
    fill = np.concatenate([logged[1:], [np.nan]])
    out, held = [], None
    for i in range(start, len(logged) - 1):
        if held is not None:
            back = (signal[i] >= mid_at) if held[0] > 0 else (signal[i] <= mid_at)
            if back:
                if np.isfinite(fill[i]):
                    out.append(held[0] * (fill[i] - held[1]) / held[2] - held[3])
                held = None
        if held is None and np.isfinite(lo[i]) and np.isfinite(hi[i]) and np.isfinite(signal[i]):
            side = 0.0
            if signal[i] <= lo[i] and signal[i - 1] > lo[i - 1]:
                side = 1.0
            elif signal[i] >= hi[i] and signal[i - 1] < hi[i - 1]:
                side = -1.0
            if side and unit[i] > 0 and np.isfinite(cost[i]) and np.isfinite(fill[i]):
                held = (side, fill[i], unit[i], cost[i])
    return np.array(out)


def band_trades(zed, logged, unit, cost, start, state):
    """A plain Bollinger fade, recording the PSY state it fired in."""
    fill = np.concatenate([logged[1:], [np.nan]])
    out, held = [], None
    for i in range(start, len(logged) - 1):
        if held is not None:
            if held["side"] * zed[i] >= 0.0:
                if np.isfinite(fill[i]):
                    held["r"] = (
                        held["side"] * (fill[i] - held["entry"]) / held["unit"] - held["cost"]
                    )
                    out.append(held)
                held = None
        if held is None and abs(zed[i]) >= BAND_K and abs(zed[i - 1]) < BAND_K:
            if unit[i] > 0 and np.isfinite(cost[i]) and np.isfinite(fill[i]):
                held = {
                    "side": -1.0 if zed[i] > 0 else 1.0,
                    "entry": fill[i],
                    "unit": unit[i],
                    "cost": cost[i],
                    **{k: v[i] for k, v in state.items()},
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
        atr = ema(true_range(high, low, close), ATR_SPAN)
        unit = atr / close
        cost = np.where(unit > 0, cost_rel / unit, np.inf)

        psy = {}
        for period in (FAST_PSY, SLOW_PSY):
            ind = PsychologicalLine(period)
            got = np.zeros(len(bars))
            for i, bar in enumerate(bars):
                ind.handle_bar(bar)
                got[i] = float(ind.value)
            psy[period] = got

        fast, slow = psy[FAST_PSY], psy[SLOW_PSY]
        # PSY's exact null: the up-count is Binomial(n, 1/2).
        psy_z = (fast / 100.0 - 0.5) / math.sqrt(0.25 / FAST_PSY)
        divergence = fast - slow
        velocity = np.concatenate([np.zeros(5), fast[5:] - fast[:-5]])
        cur_run, run_excess = runs(close > open_, RUN_SPAN)
        signed_run = cur_run * np.where(close > open_, 1.0, -1.0)

        FORMS = {
            "psy(10) plain": (fast, 50.0),
            "psy z (binomial)": (psy_z, 0.0),
            "fast - slow": (divergence, 0.0),
            "psy velocity": (velocity, 0.0),
            "longest run excess": (run_excess, 0.0),
            "signed current run": (signed_run, 0.0),
        }
        start = RANK_SPAN + SLOW_PSY + ATR_SPAN + 2
        print(f"\n########## EURUSD {label}: dynamic PSY forms, faded ##########")
        print(
            f"{'form':22s}{'trades':>8s}{'win':>7s}{'needs':>7s}{'net R/t':>9s}{'se':>7s}{'t':>6s}"
        )
        for name, (series, mid) in FORMS.items():
            lo = trailing_pct(series, RANK_SPAN, 10.0)
            hi = trailing_pct(series, RANK_SPAN, 90.0)
            net = fade(series, lo, hi, mid, logged, unit, cost, start)
            if len(net) < 50:
                print(f"{name:22s}{len(net):>8d}   too few")
                continue
            win, needs, mean, se, t = score(net)
            print(
                f"{name:22s}{len(net):>8d}{win:>7.3f}{needs:>7.3f}{mean:>+9.3f}{se:>7.3f}{t:>6.1f}"
            )

        # The use the evidence supports: PSY as a state, conditioning a band fade.
        mid_b, sd_b = rolling(close, BAND_SPAN)
        zed = np.where(sd_b > 0, (close - mid_b) / np.where(sd_b > 0, sd_b, 1.0), 0.0)
        rows = band_trades(
            zed,
            logged,
            unit,
            cost,
            start,
            {"psy": fast, "div": divergence, "vel": velocity, "run": run_excess},
        )
        if len(rows) < 100:
            continue
        net_all = np.array([t["r"] for t in rows])
        wins_all = net_all > 0
        _, _, bm, bse, bt = score(net_all)
        print(f"\nband fade base: {len(rows)} trades, {bm:+.3f} R, t {bt:.1f}")
        STATES = {
            "psy agrees w/ fade": lambda x: x["psy"] >= 60.0 if x["side"] < 0 else x["psy"] <= 40.0,
            "psy against fade": lambda x: x["psy"] <= 40.0 if x["side"] < 0 else x["psy"] >= 60.0,
            "psy balanced 40-60": lambda x: 40.0 <= x["psy"] <= 60.0,
            "divergence agrees": lambda x: x["div"] > 10.0 if x["side"] < 0 else x["div"] < -10.0,
            "velocity agrees": lambda x: x["vel"] > 10.0 if x["side"] < 0 else x["vel"] < -10.0,
            "run longer than coin": lambda x: x["run"] > 1.0,
        }
        print(
            f"{'conditioned on':22s}{'kept':>6s}{'keepW':>7s}{'keepL':>7s}"
            f"{'lift':>7s}{'net R/t':>9s}{'t':>6s}{'coin R/t':>18s}"
        )
        for name, keep in STATES.items():
            mask = np.array([bool(keep(x)) for x in rows])
            if mask.sum() < 50:
                print(f"{name:22s}{mask.mean():>6.2f}   too few kept ({int(mask.sum())})")
                continue
            kw, kl = mask[wins_all].mean(), mask[~wins_all].mean()
            _, _, mean, se, t = score(net_all[mask])
            coins = []
            for s in range(SEEDS):
                pick = np.random.default_rng(55_000 + s).random(len(net_all)) < mask.mean()
                if pick.sum() >= 50:
                    coins.append(net_all[pick].mean())
            print(
                f"{name:22s}{mask.mean():>6.2f}{kw:>7.3f}{kl:>7.3f}{kw - kl:>+7.3f}"
                f"{mean:>+9.3f}{t:>6.1f}{np.mean(coins):>+12.3f} sd {np.std(coins):>4.2f}"
            )


if __name__ == "__main__":
    main()
