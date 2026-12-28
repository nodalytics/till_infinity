"""The order book as a cost and liquidity limit on an entry, and as a reading during the trade.

Reads `strategies._book.book_view`'s readings: USD depth per band, the bid share, the spread
in bp, each side's walls and median level, all from the mid. Limits, not an edge claim.
"""

from __future__ import annotations

import functools
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from ..utils import env as shared_env

BANDS = (1, 2, 5)
STYLES = ("market", "limit")
MODES = ("off", "shadow", "on")


@dataclass(frozen=True, slots=True)
class Limits:
    """Shares are fractions; the spread caps are in bp of the mid."""

    depth_cap: float = 0.15
    #: Percent from the mid; one of `BANDS`, which `book_view` reads.
    depth_band: int = 2
    min_fill: float = 0.25
    spread_stop_fraction: float = 0.15
    spread_max_bp: float = 40.0
    max_age_s: float = 30.0
    #: Percent from the mid the walls are searched to; room's half-profit level is +10%.
    wall_range: float = 12.0


@dataclass(frozen=True, slots=True)
class Exits:
    """Book-driven exits; `shadow` counts what each would do and places nothing."""

    mode: str = "shadow"
    every_s: float = 60.0
    #: A wall is this many times the median level on its side within 2%.
    wall_frac: float = 3.0
    wall_near: float = 0.01
    stack_share: float = 0.65
    press_share: float = 0.70
    readings: int = 3
    #: How far below the trailed stop a hold may put it, as a fraction of the stop.
    hold_widen: float = 0.02


def _float(name: str, default: float, lo: float, hi: float) -> float:
    raw = shared_env.env(name)
    try:
        value = float(raw) if raw else default
    except ValueError:
        raise ValueError(f"{name}={raw}: not a number") from None
    if not lo <= value <= hi:
        raise ValueError(f"{name}={raw}: outside [{lo:g}, {hi:g}]")
    return value


@functools.cache
def limits() -> Limits:
    """Read once; a value out of range raises, so a desk refuses to start on it."""
    band = int(_float("TRADING_BOOK_DEPTH_BAND", 2, 1, 5))
    if band not in BANDS:
        raise ValueError(f"TRADING_BOOK_DEPTH_BAND={band}: one of {BANDS}")
    return Limits(
        depth_cap=_float("TRADING_BOOK_DEPTH_CAP", 0.15, 1e-6, 10.0),
        depth_band=band,
        min_fill=_float("TRADING_BOOK_MIN_FILL", 0.25, 0.0, 1.0),
        spread_stop_fraction=_float("TRADING_BOOK_SPREAD_STOP_FRACTION", 0.15, 1e-6, 10.0),
        spread_max_bp=_float("TRADING_BOOK_SPREAD_MAX_BP", 40.0, 0.1, 1e4),
        max_age_s=_float("TRADING_BOOK_MAX_AGE_S", 30.0, 1.0, 3600.0),
        wall_range=_float("TRADING_BOOK_WALL_RANGE", 12.0, 1.0, 100.0),
    )


@functools.cache
def exits() -> Exits:
    mode = shared_env.env("TRADING_BOOK_EXITS", "shadow").lower()
    if mode not in MODES:
        raise ValueError(f"TRADING_BOOK_EXITS={mode}: one of {MODES}")
    near = _float("TRADING_BOOK_WALL_NEAR", 0.01, 1e-4, 0.2)
    if near * 100 > limits().wall_range:
        raise ValueError(f"TRADING_BOOK_WALL_NEAR={near:g}: past TRADING_BOOK_WALL_RANGE")
    return Exits(
        mode=mode,
        every_s=_float("TRADING_BOOK_EXIT_EVERY_S", 60.0, 5.0, 3600.0),
        wall_frac=_float("TRADING_BOOK_WALL_USD_FRAC", 3.0, 1.0, 1e3),
        wall_near=near,
        stack_share=_float("TRADING_BOOK_STACK_SHARE", 0.65, 0.5, 1.0),
        press_share=_float("TRADING_BOOK_PRESS_SHARE", 0.70, 0.5, 1.0),
        readings=int(_float("TRADING_BOOK_EXIT_READINGS", 3, 1, 100)),
        hold_widen=_float("TRADING_BOOK_HOLD_WIDEN", 0.02, 0.0, 0.2),
    )


@dataclass(frozen=True, slots=True)
class Verdict:
    """`notional` may be sent; `reason` is the `counts` key when refused, `detail` what bound."""

    notional: float
    reason: str = ""
    detail: str = ""

    @property
    def refused(self) -> bool:
        return bool(self.reason)


def invalid(reading: Mapping[str, float]) -> str:
    """Why a reading cannot be a book around its mid, or '': a crossed spread or a wall on the
    wrong side. Strict, as the values are rounded: a tight book's spread and a wall at the touch
    read 0. A locked book is refused earlier, on its raw levels, by `_book.invalid`."""
    if float(reading.get("spread_bps", 0.0)) < 0:
        return f"spread {reading['spread_bps']} bp"
    walls = ("wall_pct", 1), ("near_wall_pct", 1), ("bid_wall_pct", -1), ("near_bid_wall_pct", -1)
    for key, sign in walls:
        if key in reading and sign * float(reading[key]) < 0:
            return f"{key} {reading[key]:+.2f}% on the wrong side of the mid"
    return ""


def book_guard(
    reading: Mapping[str, float] | None,
    side: int,
    notional: float,
    stop_fraction: float,
    entry_style: str,
    cfg: Limits,
    *,
    age_s: float | None,
    min_notional: float = 0.0,
) -> Verdict:
    """The notional an entry may send against the book, or why none.

    `notional` and `min_notional` in USD, as the reading's depth is. `stop_fraction` is the
    stop's distance over the price, 0 for none. A missing, stale or `invalid` book refuses: a fault
    rest, never an uncapped entry. A resting `limit` entry is not checked on the spread.
    """
    if entry_style not in STYLES:
        raise ValueError(f"entry_style {entry_style!r}: one of {STYLES}")
    depth_key = f"{'ask' if side > 0 else 'bid'}_usd{cfg.depth_band}"
    if not reading or age_s is None:
        return Verdict(0.0, "book_absent", "no book reading")
    if age_s > cfg.max_age_s:
        return Verdict(0.0, "book_stale", f"age {age_s:.0f}s over {cfg.max_age_s:g}s")
    has = "spread_bps" in reading and depth_key in reading
    if why := invalid(reading) if has else f"no {depth_key} or spread in the reading":
        return Verdict(0.0, "book_absent", why)
    spread = float(reading["spread_bps"])
    if entry_style == "market":
        if stop_fraction > 0:
            most = stop_fraction * cfg.spread_stop_fraction * 1e4
            if spread > most:
                share = cfg.spread_stop_fraction
                detail = f"spread {spread:.1f} bp over {most:.1f} bp, {share:g} of the stop"
                return Verdict(0.0, "book_spread", detail)
        elif spread > cfg.spread_max_bp:
            return Verdict(
                0.0, "book_spread", f"spread {spread:.1f} bp over {cfg.spread_max_bp:g} bp"
            )
    cap = cfg.depth_cap * float(reading[depth_key])
    if notional <= cap:
        return Verdict(notional)
    detail = f"{notional:.0f} over {cfg.depth_cap:g} of {depth_key} {reading[depth_key]:.0f}"
    if cap < min_notional or cap < cfg.min_fill * notional:
        return Verdict(0.0, "book_thin", detail)
    return Verdict(cap, "", detail)


def scale(verdict: Verdict, notional: float) -> float:
    """The share of the intended size the verdict lets through, 1 when uncapped."""
    return verdict.notional / notional if notional > 0 else 0.0


# ---- during the trade: pure over readings, oldest first ----


def wall_ahead(reading: Mapping[str, float] | None, take_at: float, x: Exits, side: int = 1) -> str:
    """A wall within `wall_near` of the mid the way the trade profits and short of `take_at`:
    asks above for a long, bids below for a short. What it is, or ''."""
    if not reading or take_at <= 0 or invalid(reading):
        return ""
    name, pre = ("ask", "") if side > 0 else ("bid", "bid_")
    keys = (f"near_{pre}wall_usd", f"near_{pre}wall_pct", f"{name}_median_usd", "book_mid")
    wall, pct, median, price = (reading.get(k, 0.0) for k in keys)
    if not (wall > 0 and median > 0 and price > 0 and 0 <= side * pct <= x.wall_near * 100):
        return ""
    at = price * (1 + pct / 100)
    if wall < x.wall_frac * median or side * (at - take_at) >= 0:
        return ""
    short = abs(1 - at / take_at) * 100
    return (
        f"{name} wall {wall:.0f} at {pct:+.2f}%, {short:.2f}% short of the take level, "
        f"{wall / median:.1f}x the median level"
    )


def wall_blind(reading: Mapping[str, float] | None, x: Exits, side: int = 1) -> bool:
    """That side's levels stop short of `wall_near`, so no wall there is not known."""
    seen = (reading or {}).get("wall_range_seen" if side > 0 else "bid_wall_range_seen")
    return seen is not None and seen < x.wall_near * 100


def _streak(history: Sequence[Mapping[str, float] | None], n: int, ok) -> bool:
    last = list(history)[-n:]
    return len(last) == n and all(r is not None and "imb1" in r and ok(r["imb1"]) for r in last)


def stacking(history: Sequence[Mapping[str, float] | None], x: Exits, side: int = 1) -> bool:
    """The trade's own side of the book - bids for a long, asks for a short - holds
    `stack_share` within 1% on each of the last `readings`; a gap breaks it."""
    return _streak(history, x.readings, lambda imb: (imb if side > 0 else 1 - imb) >= x.stack_share)


def pressing(history: Sequence[Mapping[str, float] | None], x: Exits) -> bool:
    """Asks hold at least `press_share` within 1% on each of the last `readings`."""
    return _streak(history, x.readings, lambda imb: 1 - imb >= x.press_share)


def held_stop(
    stop: float, first_stop: float, price: float, x: Exits, side: int = 1
) -> float | None:
    """A trailed stop moved `hold_widen` away from a price within it, never past the first
    stop; None when the price is clear of the stop or there is no room to move it."""
    if side * (price - stop * (1 + side * x.hold_widen)) > 0 or side * (stop - first_stop) <= 0:
        return None
    want = stop * (1 - side * x.hold_widen)
    want = max(want, first_stop) if side > 0 else min(want, first_stop)
    return want if side * (stop - want) > 0 else None
