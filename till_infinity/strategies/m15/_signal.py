"""`m15`'s signal as pure functions of closed bars, imported by the parity harness as well."""

from __future__ import annotations

from collections.abc import Sequence


def percent_k(high: Sequence[float], low: Sequence[float], close: Sequence[float]) -> float:
    """Stochastic %K on 0..100 over every bar given, the last one closed; 50 on a flat window."""
    hh, ll = max(high), min(low)
    if hh <= ll:
        return 50.0
    return 100.0 * (close[-1] - ll) / (hh - ll)


def state(k: float, upper: float = 80.0, lower: float = 20.0) -> int:
    """-1 above `upper`, +1 below `lower`: a fade of the stochastic extreme."""
    if k > upper:
        return -1
    if k < lower:
        return 1
    return 0


def entry(before: int, now: int) -> int:
    """The side to enter when the state changes to a non-zero value, else 0."""
    return now if now not in (0, before) else 0


def pip(symbol: str) -> float:
    """The channel's pip: 0.01 on JPY quotes, 0.1 on gold, 0.0001 otherwise."""
    if symbol.startswith("XAU"):
        return 0.1
    return 0.01 if "JPY" in symbol else 0.0001


def bracket(side: int, price: float, pip_size: float, stop_pips: float, target_pips: float):
    """`(stop, target)` at fixed pip distances from `price`, as the channel posts them."""
    return price - side * stop_pips * pip_size, price + side * target_pips * pip_size
