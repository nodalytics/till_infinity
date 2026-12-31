"""Whether room's market lets each side trade this hour: room trades on these, and the
market watcher announces them, so the two cannot disagree."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from . import actors
from .market import HOUR_MS, Btc, btc_short, btc_size


def fresh(payload: Mapping | None, now_ms: int, hours: float) -> Mapping | None:
    """`payload`, or None when absent or older than `hours` by its `at` (ms)."""
    if payload is None or now_ms - int(payload.get("at", 0)) > hours * HOUR_MS:
        return None
    return payload


@dataclass(frozen=True, slots=True)
class LongBounds:
    flush_rule: bool
    btc_filter: bool
    bounce_size: float
    mood_min: float


def long_gate(
    gauges: Mapping[str, Mapping | None], now_ms: int, b: LongBounds
) -> tuple[str, float, float | None, bool | None]:
    """Why the market is closed to new longs, the size, the mood and the flush; the reason
    is empty when open."""
    flush = fresh(gauges.get(actors.FLUSH), now_ms, 48)
    flush_on = None if flush is None else bool(flush.get("on"))
    if b.flush_rule and flush_on is not False:
        return ("flush" if flush_on else "flush_unmeasured"), 0.0, None, flush_on
    size = 1.0
    if b.btc_filter:
        btc = fresh(gauges.get(actors.BTC), now_ms, 1)
        if btc is None:
            return "btc_unmeasured", 0.0, None, flush_on
        size = btc_size(Btc(float(btc["d30"]), float(btc["d7"])), b.bounce_size)
        if not size:
            return "btc", 0.0, None, flush_on
    m = fresh(gauges.get(actors.MOOD), now_ms, 1)
    mood = None if m is None or m.get("mood") is None else float(m["mood"])
    if mood is None or not mood >= b.mood_min:
        return "mood", size, mood, flush_on
    return "", size, mood, flush_on


@dataclass(frozen=True, slots=True)
class ShortBounds:
    btc_min: float
    btc_max: float
    stale_hours: float
    #: `isolated` or `cross`, as the account must hold it.
    margin: str


def short_gate(
    gauges: Mapping[str, Mapping | None], now_ms: int, b: ShortBounds, margin_held: str
) -> tuple[str, str]:
    """Why the short side rests and the reading that bound; empty when it may sell."""
    windows = (
        (actors.BTC, b.stale_hours), (actors.MOOD, b.stale_hours),
        (actors.PERPS, b.stale_hours), (actors.PUMP, 48.0),
    )  # fmt: skip
    stale = [t for t, hours in windows if fresh(gauges.get(t), now_ms, hours) is None]
    if stale:
        return "stale", ",".join(stale)
    want = f"{b.margin.upper()}_MARGIN"
    if margin_held != want:
        return "margin", f"account margin mode {margin_held}, not {want}"
    btc = gauges[actors.BTC] or {}
    d30 = float(btc["d30"])
    if not btc_short(Btc(d30, float(btc["d7"])), b.btc_min, b.btc_max):
        return "btc", f"BTC 30d {d30:+.1%} outside {b.btc_min:+.0%}..{b.btc_max:+.0%}"
    pump = gauges[actors.PUMP] or {}
    if pump.get("on"):
        return "pump", f"pump day {pump.get('last')} until {pump.get('until')}"
    return "", ""
