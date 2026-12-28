"""The operator's switches for room's short side, read once when the desk is built."""

from __future__ import annotations

from dataclasses import dataclass

from ...utils import env as shared_env


@dataclass(frozen=True, slots=True)
class ShortSettings:
    on: bool
    max_leverage: int


def short_settings() -> ShortSettings:
    """`TRADING_ROOM_SHORTS` (on unless 0) and `TRADING_ROOM_PERP_MAX_LEVERAGE` (3).
    A leverage under 1 is refused here, at start, rather than on the first short."""
    on = shared_env.flag("TRADING_ROOM_SHORTS", True)
    most = shared_env.whole("TRADING_ROOM_PERP_MAX_LEVERAGE", 3)
    if most < 1:
        raise ValueError(f"TRADING_ROOM_PERP_MAX_LEVERAGE={most}: leverage is at least 1")
    return ShortSettings(on, most)
