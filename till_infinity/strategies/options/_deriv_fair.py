"""Closed-form fair value of Deriv's fixed-payout contracts on a driftless GBM.

Per unit of payout. The Volatility indices are GBM martingales at the volatility
in their names (measured within 0.49% in quant-research `deriving.md`), so on
them a quote minus this value is the house margin, with no model in it.
"""

from __future__ import annotations

import math
from statistics import NormalDist

_N = NormalDist()

#: Broadie-Glasserman: a barrier watched every `dt` acts like a continuous one moved
#: `exp(0.5826 sigma sqrt(dt))` further away.
BG = 0.5826

#: Stated annual volatility and tick interval in seconds, from Deriv's own page
#: ("constant volatilities from 10% to 250%", ticks every 2 s, or 1 s for `1HZ`).
GBM_INDICES: dict[str, tuple[float, float]] = {
    **{f"R_{v}": (v / 100, 2.0) for v in (10, 25, 50, 75, 100)},
    **{f"1HZ{v}V": (v / 100, 1.0) for v in (10, 25, 50, 75, 100, 150, 250)},
}

YEAR_S = 365 * 86_400


def _d2(spot: float, strike: float, sigma: float, t: float) -> float:
    return (math.log(spot / strike) - sigma * sigma * t / 2) / (sigma * math.sqrt(t))


def ends_above(spot: float, strike: float, sigma: float, t: float) -> float:
    """P(S_T > strike): Rise at the entry spot, Higher at a barrier."""
    return _N.cdf(_d2(spot, strike, sigma, t))


def touches(spot: float, barrier: float, sigma: float, t: float, dt: float = 0.0) -> float:
    """P(the path reaches `barrier` by `t`), watched every `dt` seconds of year-fraction."""
    if barrier == spot:
        return 1.0
    up = barrier > spot
    shift = math.exp(BG * sigma * math.sqrt(dt)) if dt > 0 else 1.0
    h = barrier * shift if up else barrier / shift
    b = math.log(h / spot)
    nu = -sigma * sigma / 2
    s = sigma * math.sqrt(t)
    sign = -1.0 if up else 1.0
    return _N.cdf(sign * (b - nu * t) / s) + math.exp(2 * nu * b / (sigma * sigma)) * _N.cdf(
        sign * (b + nu * t) / s
    )


def fair(
    contract_type: str,
    spot: float,
    sigma: float,
    seconds: float,
    barrier: float | None = None,
    barrier2: float | None = None,
    tick_seconds: float = 0.0,
) -> float:
    """Fair price per unit payout. Barriers are absolute prices; Rise/Fall use the spot."""
    t, dt = seconds / YEAR_S, tick_seconds / YEAR_S
    kind = contract_type.upper()
    if kind in ("CALL", "CALLE", "PUT", "PUTE") and barrier is None:
        barrier = spot
    if kind in ("CALL", "CALLE", "HIGHER"):
        return ends_above(spot, barrier, sigma, t)  # type: ignore[arg-type]
    if kind in ("PUT", "PUTE", "LOWER"):
        return 1.0 - ends_above(spot, barrier, sigma, t)  # type: ignore[arg-type]
    if kind == "ONETOUCH":
        return touches(spot, barrier, sigma, t, dt)  # type: ignore[arg-type]
    if kind == "NOTOUCH":
        return 1.0 - touches(spot, barrier, sigma, t, dt)  # type: ignore[arg-type]
    if kind in ("EXPIRYRANGE", "EXPIRYMISS"):
        high, low = max(barrier, barrier2), min(barrier, barrier2)  # type: ignore[type-var]
        inside = ends_above(spot, low, sigma, t) - ends_above(spot, high, sigma, t)
        return inside if kind == "EXPIRYRANGE" else 1.0 - inside
    raise ValueError(f"no closed form for {contract_type}")


def absolute(spot: float, barrier: str | float | None) -> float | None:
    """Deriv barriers are relative when signed ("+20", "-0.5"), absolute otherwise."""
    if barrier is None:
        return None
    text = str(barrier)
    return spot + float(text) if text[:1] in "+-" else float(text)
