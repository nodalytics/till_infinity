"""Liquidate-and-halt for the `room` rule alone, at a drawdown from its own peak.

The equity is the rule's budget plus what its own trades made, never the
account's: on a venue shared with other rules their losses must not halt this
one, and this one's halt must not sell theirs. The state is kept like
`risk/day.py`'s, in the node's cache, so a restart does not lift a halt.
"""

from __future__ import annotations

import json
from dataclasses import dataclass


@dataclass(slots=True)
class Halt:
    #: The budget the drawdown counts from, in the quote currency.
    capital: float
    #: Fraction below the peak that halts: 0.25 halts at 75% of it.
    drawdown: float
    peak: float = 0.0
    halted: str = ""

    def __post_init__(self) -> None:
        self.peak = self.peak or self.capital

    def equity(self, realised: float, open_value: float) -> float:
        """Budget plus closed P&L plus open trades marked at the last price."""
        return self.capital + realised + open_value

    def check(self, equity: float) -> str:
        """The reason to halt now, once; empty while it holds or after it has fired."""
        self.peak = max(self.peak, equity)
        if self.halted or equity > self.peak * (1.0 - self.drawdown):
            return ""
        self.halted = (
            f"equity {equity:.2f} is {1 - equity / self.peak:.1%} below its peak {self.peak:.2f}"
        )
        return self.halted

    def resume(self, realised: float) -> None:
        """The peak starts again from the budget plus closed P&L, as an operator's resume does."""
        self.halted = ""
        self.peak = self.capital + realised

    def state(self) -> bytes:
        return json.dumps({"peak": self.peak, "halted": self.halted}).encode()

    def restore(self, raw: bytes | None) -> None:
        if not raw:
            return
        kept = json.loads(raw)
        self.peak = float(kept.get("peak") or self.capital)
        self.halted = str(kept.get("halted") or "")
