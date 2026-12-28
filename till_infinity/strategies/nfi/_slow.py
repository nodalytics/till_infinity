"""4h and 1d trend readings for an NFI entry, from closed 4h candles; a day is its UTC six.

Measured as entry gates in `quant-research` `research/docs/nfi-htf.md`: of 30 cells only
V2 on `h4` cleared random rejection at the same rate and the deflated bar under both errors.
"""

from __future__ import annotations

import json
import math
from typing import Any

H4, DAY = 14_400, 86_400
#: Closed 4h candles kept, 250 days: a 1d EMA50 seeded later than ~150 days back reads off
#: the measured one, which ran over the whole history.
KEEP = 1_500
#: The gates a rule may name; the BTC and drawdown arms measured worse than random.
#: Bars an EMA50 must have seen before it is read: under 150 it is mostly its own seed, where
#: the measured one ran over each coin's whole history.
SEEN = 150
GATES = {"h4": ("trend_4h",), "d1": ("trend_1d",), "both": ("trend_4h", "trend_1d")}


def ema(xs: list[float], n: int) -> list[float]:
    """TA-Lib's EMA: NaN until n values, seeded with their mean."""
    out = [math.nan] * len(xs)
    if len(xs) < n:
        return out
    k, value = 2.0 / (n + 1), math.fsum(xs[:n]) / n
    out[n - 1] = value
    for i in range(n, len(xs)):
        value += k * (xs[i] - value)
        out[i] = value
    return out


def _trend(closes: list[float], lag: int) -> dict[str, Any]:
    """Close above its EMA50 and the EMA50 above its value `lag` bars back; {} until read."""
    if len(closes) < SEEN:
        return {}
    e = ema(closes, 50)
    up = closes[-1] > e[-1] > e[-1 - lag]
    return {"trend": "up" if up else "down", "dist": round(closes[-1] / e[-1] - 1, 4)}


class Slow:
    """Closed 4h candles by open time, from the venue's history or folded from 5m candles."""

    def __init__(self) -> None:
        self.bars: dict[int, tuple[float, float]] = {}
        self.part: list[Any] | None = None

    def add(self, t_open: int, high: float, close: float) -> None:
        self.bars[t_open] = (high, close)
        if len(self.bars) > KEEP:
            del self.bars[min(self.bars)]

    def fold(self, t_open: int, high: float, close: float, step: int) -> None:
        """One candle of `step` seconds; its 4h candle is added when it closes, unless the
        first candle seen was not its first, which would understate the high."""
        start = t_open - t_open % H4
        if self.part is None or self.part[0] != start:
            self.part = [start, high, close, t_open == start]
        else:
            self.part[1], self.part[2] = max(self.part[1], high), close
        if t_open + step == start + H4 and self.part[3]:
            self.add(start, self.part[1], self.part[2])

    def readings(self) -> dict[str, Any]:
        """Absent until read: 4h needs 150 candles, 1d 150 days, the 30-day high 30 days.
        `dd_30d` is the last 4h close against the highest high of the last 30 closed days."""
        if not self.bars:
            return {}
        times = sorted(self.bars)
        closes = [self.bars[t][1] for t in times]
        days: dict[int, list[float]] = {}
        for t in times:
            high, close = self.bars[t]
            day = days.setdefault(t - t % DAY, [high, close])
            day[0], day[1] = max(day[0], high), close
        if (times[-1] + H4) % DAY:
            days.pop(times[-1] - times[-1] % DAY)
        out: dict[str, Any] = {}
        for name, closes_, lag in (("4h", closes, 6), ("1d", [d[1] for d in days.values()], 5)):
            read = _trend(closes_, lag)
            if read:
                out[f"trend_{name}"], out[f"dist_{name}"] = read["trend"], read["dist"]
        highs = [d[0] for d in days.values()]
        if len(highs) >= 30:
            out["dd_30d"] = round(closes[-1] / max(highs[-30:]) - 1, 4)
        return out


def admits(readings: dict[str, Any], gate: str) -> bool:
    """Whether `gate` lets a long through; a reading not yet available admits, as measured."""
    return all(readings.get(key, "up") == "up" for key in GATES.get(gate, ()))


def line(readings: dict[str, Any], prefix: str = "") -> str:
    """`4h ⬆️ · 1d ⬇️` for the signal; an absent reading drops its part. `prefix` reads the
    `btc_` copies."""
    arrow = {"up": "⬆️", "down": "⬇️"}
    keys = [(n, f"{prefix}trend_{n}") for n in ("4h", "1d")]
    return " · ".join(f"{n} {arrow[readings[k]]}" for n, k in keys if k in readings)


#: BTC's readings on a venue, written by that venue's screener, read by every NFI desk on it.
LEADER = "BTCUSDT"
LEADER_KEY = "nfi.btc.{venue}"
#: Older than this and BTC's readings are not shown: a 4h candle and a missed refresh.
LEADER_AGE_S = 6 * 3600.0


def write_leader(cache: Any, venue: str, readings: dict[str, Any], at_s: float) -> None:
    body = {"at": at_s, "readings": readings}
    cache.add(LEADER_KEY.format(venue=venue), json.dumps(body).encode())


def read_leader(cache: Any, venue: str, now_s: float) -> dict[str, Any]:
    """BTC's 4h and 1d readings on `venue` as `btc_`-prefixed keys; empty when none or stale."""
    try:
        raw = cache.get(LEADER_KEY.format(venue=venue))
        saved = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    if not saved or now_s - float(saved.get("at") or 0) > LEADER_AGE_S:
        return {}
    keep = ("trend_4h", "trend_1d", "dist_4h", "dist_1d")
    return {f"btc_{k}": v for k, v in (saved.get("readings") or {}).items() if k in keep}
