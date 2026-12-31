"""The operator's switches for room's perps, read once when the desk is built."""

from __future__ import annotations

from dataclasses import dataclass

from ...utils import env as shared_env


@dataclass(frozen=True, slots=True)
class ShortSettings:
    #: The whole short side; each variant below needs it on too.
    on: bool
    a2fail: bool
    a: bool
    max_leverage: int

    @property
    def rules(self) -> tuple[str, ...]:
        """The short variants that may sell."""
        if not self.on:
            return ()
        return tuple(r for r, armed in (("A2-fail", self.a2fail), ("A-short", self.a)) if armed)


def short_settings() -> ShortSettings:
    """`TRADING_ROOM_SHORTS` (on), `TRADING_ROOM_SHORT_A2FAIL` (on), `TRADING_ROOM_SHORT_A`
    (off) and `TRADING_ROOM_PERP_MAX_LEVERAGE` (3); a leverage under 1 is refused at start."""
    most = shared_env.whole("TRADING_ROOM_PERP_MAX_LEVERAGE", 3)
    if most < 1:
        raise ValueError(f"TRADING_ROOM_PERP_MAX_LEVERAGE={most}: leverage is at least 1")
    return ShortSettings(
        on=shared_env.flag("TRADING_ROOM_SHORTS", True),
        a2fail=shared_env.flag("TRADING_ROOM_SHORT_A2FAIL", True),
        a=shared_env.flag("TRADING_ROOM_SHORT_A", False),
        max_leverage=most,
    )


def btc_turn_breakeven() -> bool:
    """`TRADING_ROOM_BTC_TURN_BREAKEVEN`, off unless set: longs keep their stop on a BTC turn."""
    return shared_env.flag("TRADING_ROOM_BTC_TURN_BREAKEVEN", False)


def weekend_rest() -> bool:
    """`TRADING_ROOM_WEEKEND_REST`, off unless set: longs rest on a UTC Saturday or Sunday."""
    return shared_env.flag("TRADING_ROOM_WEEKEND_REST", False)


def one_bet_per_coin() -> bool:
    """`TRADING_ROOM_ONE_BET_PER_COIN`, off unless set: a long is passed over while another
    desk holds or is entering the coin on any venue; the first to place keeps it."""
    return shared_env.flag("TRADING_ROOM_ONE_BET_PER_COIN", False)


#: `spot` buys every long on spot, as room always has; `auto` lets `_venue.choose` pick a perp.
LONG_VENUES = ("spot", "auto")


def long_venue() -> str:
    """`TRADING_ROOM_LONG_VENUE`, `spot` unless set; anything else is refused at start."""
    said = shared_env.env("TRADING_ROOM_LONG_VENUE", "spot").strip().lower()
    if said not in LONG_VENUES:
        raise ValueError(f"TRADING_ROOM_LONG_VENUE={said!r}: one of {', '.join(LONG_VENUES)}")
    return said
