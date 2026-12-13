"""A holding as MT5 reports it.

**Three of the twelve fields are that terminal's**, which is a different
balance from `symbols.SymbolSpec` next door, where ten of fifteen were. A
position is a market fact - every venue has one, with a side, a volume and an
open price - so what makes this MT5's is narrower:

* `ticket` is MetaTrader's name for the venue's handle on the holding. The
  concept is universal; the word and the integer type are not.
* `magic` is an int the desk encodes a strategy id into, because MT5 gives no
  other per-order tag. See `venues/mt5/magic.py` for the roster.
* `comment` is free text the desk writes a rule tag into for the same reason,
  and is read back four characters from the end.

It sits here rather than in `facts/` because a holding this shape only comes
from that terminal, and because `venues/mt5/execution.py` closes one **by
ticket** - the account is hedging, so an opposite order opens a second
position instead of closing the first.

What the packages below the venue needed was not this class but an
identifier they could key on, so `risk/exposure.Held` names the three members
they read and both of them take that. `ticket` reaching the dashboard is the
clearest case: `node/api/book.py` puts it in a `Mismatch` so an operator can
go and find the holding, and never asks what kind of number it is.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from ...utils.side import Side

#: Patch point for `age`, and the same one-liner `facts/models.py` keeps for
#: its own timestamps. Nothing in the suite replaces it today; it stays a name
#: rather than a `time.time()` call so that a test which needs to can.
_now = time.time


@dataclass(frozen=True, slots=True)
class Position:
    """One open trade, as the broker currently sees it."""

    ticket: int
    symbol: str
    side: Side
    volume: float
    price_open: float
    stop: float = 0.0
    target: float = 0.0
    price_current: float = 0.0
    profit: float = 0.0
    opened: float = 0.0
    comment: str = ""
    magic: int = 0

    @property
    def age(self) -> float:
        return max(0.0, _now() - self.opened) if self.opened else 0.0

    def __str__(self) -> str:
        return (
            f"#{self.ticket} {self.side} {self.volume:g} {self.symbol} "
            f"@ {self.price_open:.5g} ({self.profit:+.2f})"
        )
