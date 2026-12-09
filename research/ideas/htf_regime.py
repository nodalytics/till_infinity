"""Does the 4H ADX regime decide whether a fast-clock band fade works?

An earlier pass split 5m and 15m band fades by the ADX **of their own clock**
and found the ranging regime was the worse place to fade. That was not a test
of the usual claim, which names **ADX(14) on the 4H chart**: a 14-bar ADX at
5m spans 70 minutes and is not a regime at all. Only the 4h rows measured the
claim as stated, and they had 54 to 328 trades.

So the regime is taken from the 4h series and applied to faster trades, which
is how a higher-timeframe filter is actually used.

**The 4h bar must be a closed one.** At a 15m bar stamped 10:15 the 4h bar
covering 08:00-12:00 has not finished, and reading its ADX would be reading
the future of the very window the trade sits inside. Bars here are stamped at
their close, so the prevailing regime is the last 4h bar whose stamp is at or
before the fast bar's stamp - which is what `searchsorted(..., "right") - 1`
returns.

Also reported: how often price actually reaches 2 sd. The claim's premise is
that fat tails make a band touch less meaningful than the Gaussian 4.55%
implies, and that is checkable directly rather than assumed.

Run:  .venv/bin/python research/ideas/htf_regime.py
"""

from __future__ import annotations

import math
import warnings

import numpy as np

warnings.filterwarnings("ignore")

from nautilus_trader.persistence.catalog import ParquetDataCatalog  # noqa: E402

CATALOGUE = "/home/ose/till-data/ema-eurusd"
BAND_SPAN = 20
BAND_K = 2.0
ATR_SPAN = 14
ADX_SPAN = 14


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


def adx(high: np.ndarray, low: np.ndarray, close: np.ndarray, span: int) -> np.ndarray:
    up = np.diff(high, prepend=high[0])
    down = -np.diff(low, prepend=low[0])
    plus = np.where((up > down) & (up > 0), up, 0.0)
    minus = np.where((down > up) & (down > 0), down, 0.0)
    atr = ema(true_range(high, low, close), span)
    safe = np.where(atr > 0, atr, np.inf)
    di_p = 100.0 * ema(plus, span) / safe
    di_m = 100.0 * ema(minus, span) / safe
    total = di_p + di_m
    dx = 100.0 * np.abs(di_p - di_m) / np.where(total > 0, total, np.inf)
    return ema(dx, span)


def rolling(values: np.ndarray, span: int) -> tuple[np.ndarray, np.ndarray]:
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


def grab(cat: ParquetDataCatalog, spec: str) -> dict:
    bars = cat.bars(bar_types=[f"EURUSD.MT5-{spec}"])
    return {
        "high": np.array([float(b.high) for b in bars]),
        "low": np.array([float(b.low) for b in bars]),
        "close": np.array([float(b.close) for b in bars]),
        "ts": np.array([b.ts_event for b in bars], dtype=np.int64),
    }


def fades(data: dict, regime: np.ndarray, cost_rel: float, far: bool) -> list[dict]:
    close, high, low = data["close"], data["high"], data["low"]
    mid, sd = rolling(close, BAND_SPAN)
    zed = np.where(sd > 0, (close - mid) / np.where(sd > 0, sd, 1.0), 0.0)
    atr = ema(true_range(high, low, close), ATR_SPAN)
    unit = atr / close
    cost = np.where(unit > 0, cost_rel / unit, np.inf)
    logged = np.log(close)
    fill = np.concatenate([logged[1:], [np.nan]])
    target = BAND_K if far else 0.0

    out: list[dict] = []
    held = None
    for i in range(BAND_SPAN + ATR_SPAN, len(close) - 1):
        if held is not None:
            here = held["side"] * zed[i]
            if here >= target or here <= -2.0 * BAND_K:
                if np.isfinite(fill[i]):
                    held["r"] = (
                        held["side"] * (fill[i] - held["entry"]) / held["unit"] - held["cost"]
                    )
                    out.append(held)
                held = None
        if held is None and abs(zed[i]) >= BAND_K and abs(zed[i - 1]) < BAND_K:
            if unit[i] <= 0 or not np.isfinite(cost[i]) or not np.isfinite(fill[i]):
                continue
            held = {
                "side": -1.0 if zed[i] > 0 else 1.0,
                "entry": fill[i],
                "unit": unit[i],
                "cost": cost[i],
                "adx": regime[i],
            }
    return out


def report(rows: list[dict], label: str, target: str, cuts) -> None:
    for name, lo, hi in cuts:
        part = [t for t in rows if lo <= t["adx"] < hi]
        if len(part) < 50:
            print(f"{label:6s}{target:7s}{name:11s}{len(part):>8d}   too few")
            continue
        net = np.array([t["r"] for t in part])
        wins, losses = net[net > 0], net[net <= 0]
        mw = wins.mean() if len(wins) else 0.0
        ml = -losses.mean() if len(losses) else 0.0
        needs = ml / (mw + ml) if (mw + ml) > 0 else float("nan")
        se = net.std(ddof=1) / math.sqrt(len(net))
        print(
            f"{label:6s}{target:7s}{name:11s}{len(part):>8d}{(net > 0).mean():>7.3f}"
            f"{needs:>7.3f}{net.mean():>+9.3f}{se:>7.3f}"
            f"{net.mean() / se if se > 0 else 0:>6.1f}"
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

    slow = grab(cat, "4-HOUR-LAST-EXTERNAL")
    slow_adx = adx(slow["high"], slow["low"], slow["close"], ADX_SPAN)

    print("\n=== how often price actually reaches 2 sd ===")
    print(f"{'clock':7s}{'bars':>9s}{'touch rate':>12s}{'gaussian':>10s}{'ratio':>7s}")
    for spec, label in (
        ("5-MINUTE-LAST-EXTERNAL", "5m"),
        ("15-MINUTE-LAST-EXTERNAL", "15m"),
        ("1-HOUR-LAST-EXTERNAL", "1h"),
        ("4-HOUR-LAST-EXTERNAL", "4h"),
    ):
        d = grab(cat, spec)
        mid, sd = rolling(d["close"], BAND_SPAN)
        z = np.where(sd > 0, (d["close"] - mid) / np.where(sd > 0, sd, 1.0), 0.0)
        live = z[BAND_SPAN:]
        rate = float((np.abs(live) >= BAND_K).mean())
        print(f"{label:7s}{len(live):>9,}{rate:>12.4f}{0.0455:>10.4f}{rate / 0.0455:>7.2f}")

    cuts = (("adx < 20", 0.0, 20.0), ("20-25", 20.0, 25.0), ("adx > 25", 25.0, 1e9))
    print("\n=== fast-clock band fades, split by the 4H ADX regime ===")
    print(
        f"{'clock':6s}{'target':7s}{'4h regime':11s}{'trades':>8s}{'win':>7s}"
        f"{'needs':>7s}{'net R/t':>9s}{'se':>7s}{'t':>6s}"
    )
    for spec, label in (
        ("5-MINUTE-LAST-EXTERNAL", "5m"),
        ("15-MINUTE-LAST-EXTERNAL", "15m"),
        ("1-HOUR-LAST-EXTERNAL", "1h"),
    ):
        fast = grab(cat, spec)
        # The last 4h bar that had already CLOSED at each fast bar.
        where = np.searchsorted(slow["ts"], fast["ts"], side="right") - 1
        regime = np.where(where >= 0, slow_adx[np.clip(where, 0, None)], np.nan)
        for far in (False, True):
            rows = fades(fast, regime, cost_rel, far)
            rows = [t for t in rows if np.isfinite(t["adx"])]
            report(rows, label, "far" if far else "mid", cuts)


if __name__ == "__main__":
    main()
