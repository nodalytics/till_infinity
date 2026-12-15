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
    **{f"1HZ{v}V": (v / 100, 1.0) for v in (10, 15, 25, 30, 50, 75, 90, 100, 150, 250)},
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


#: Step indices move exactly one step up or down every second, with equal chance.
#: Measured on 2,000 ticks each: every move one step, every interval 1 s, up share
#: 0.476 to 0.519 against a standard error of 0.011.
STEP_INDICES: dict[str, float] = {
    "stpRNG": 0.1,
    "stpRNG2": 0.2,
    "stpRNG3": 0.3,
    "stpRNG4": 0.4,
    "stpRNG5": 0.5,
}


def _binomial_tail(n: int, at_least: int) -> float:
    """P(K >= at_least) for K ~ Binomial(n, 1/2), exact."""
    if at_least <= 0:
        return 1.0
    if at_least > n:
        return 0.0
    # Integer division: 2.0**n overflows a float past n = 1023, about 17 minutes.
    return sum(math.comb(n, k) for k in range(at_least, n + 1)) / (1 << n)


def step_fair(
    contract_type: str, spot: float, barrier: float, step: float, seconds: float
) -> float:
    """Rise/fall on a step index, exact: after n one-second steps the move is
    step * (2K - n), K ~ Binomial(n, 1/2). The entry spot is the tick one second after
    the start, so a contract of `seconds` spans seconds - 1 steps (59 at 1 minute,
    measured on demo contracts): an odd count, where no finish can tie the barrier."""
    n = round(seconds) - 1
    need = round((barrier - spot) / step)
    kind = contract_type.upper()
    # 2K - n > need  <=>  K > (n + need) / 2
    above = _binomial_tail(n, math.floor((n + need) / 2) + 1)
    at_or_above = _binomial_tail(n, math.ceil((n + need) / 2))
    if kind in ("CALL", "HIGHER"):
        return above
    if kind == "CALLE":
        return at_or_above
    if kind in ("PUT", "LOWER"):
        return 1.0 - at_or_above
    if kind == "PUTE":
        return 1.0 - above
    raise ValueError(f"no step-index form for {contract_type}")


def value_of(
    underlying: str,
    contract_type: str,
    spot: float,
    seconds: float,
    barrier: float | None = None,
    barrier2: float | None = None,
) -> float:
    """Fair value per unit payout on the model the underlying follows. KeyError when it
    follows neither: jumps, booms and crashes have no closed form here."""
    if underlying in STEP_INDICES:
        return step_fair(
            contract_type, spot, spot if barrier is None else barrier,
            STEP_INDICES[underlying], seconds,
        )  # fmt: skip
    sigma, tick = GBM_INDICES[underlying]
    return fair(contract_type, spot, sigma, seconds, barrier, barrier2, tick_seconds=tick)


def absolute(spot: float, barrier: str | float | None) -> float | None:
    """Deriv barriers are relative when signed ("+20", "-0.5"), absolute otherwise."""
    if barrier is None:
        return None
    text = str(barrier)
    return spot + float(text) if text[:1] in "+-" else float(text)
