"""Which way a trade points.

**In `utils` because both `facts` and `adapters` need it** and neither may
import the other: `facts` holds claims about markets, an adapter speaks one
broker's API, and a buy/sell enum is neither. `utils/magic.py` sits here for
the same reason, and `utils` is the only package every layer can reach.

**Not Nautilus's `OrderSide`.** That enum carries a third member,
`NO_ORDER_SIDE`, and offers no `sign`, `opposite` or `from_direction`. This one
is deliberately two-valued, and `from_direction` returning `None` is the point
of it: a signal with an empty direction is not a weak buy. Code that talks to
the engine converts at the boundary, which is where `adapters/mt5/execution.py`
already maps MT5's integers.
"""

from __future__ import annotations

from enum import StrEnum


class Side(StrEnum):
    """Which way. `direction` on a signal is "up"/"down"; this is buy/sell."""

    BUY = "buy"
    SELL = "sell"

    @classmethod
    def from_direction(cls, direction: str) -> Side | None:
        """Map a signal's direction onto a side, or None if it claims neither.

        A signal with an empty direction is not a weak buy - it is a reading
        that declined to call one, and turning that into a trade would invent
        a conviction nobody had.
        """
        return {"up": cls.BUY, "down": cls.SELL}.get(direction.strip().lower())

    @property
    def sign(self) -> int:
        """+1 for a buy, -1 for a sell. Every price arithmetic below uses it."""
        return 1 if self is Side.BUY else -1

    @property
    def opposite(self) -> Side:
        return Side.SELL if self is Side.BUY else Side.BUY
