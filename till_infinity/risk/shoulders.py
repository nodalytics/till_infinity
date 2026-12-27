"""The `head_shoulders` book's kill switch: every desk of the rule as one book.

Each condition stops entries and leaves positions to their stop and target. The day loss lifts
at the next UTC day; the rest reset by hand only, by deleting `KEY` from the node's cache, so a
restart does not lift them. Amounts are account currency; `risk` is one trade's sized risk.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass

KEY = "head_shoulders:halt"


@dataclass(slots=True)
class Halt:
    #: Realised and floating loss inside one UTC day, in trades' risk, that stops entries.
    day_loss_r: float = 3.0
    #: Fall of realised P&L from its peak, in trades' risk; by hand.
    drawdown_r: float = 8.0
    #: Consecutive losing closes across the book; by hand.
    losers: int = 6
    #: Orders the venue or the risk engine refused inside one UTC day; by hand.
    rejects: int = 3
    day: int = -1
    day_realised: float = 0.0
    realised: float = 0.0
    peak: float = 0.0
    run: int = 0
    rejected: int = 0
    halted: str = ""

    def _roll(self, day: int) -> None:
        if day != self.day:
            self.day, self.day_realised, self.rejected = day, 0.0, 0

    def closed(self, pnl: float, day: int, risk: float) -> str:
        """A position of the book closed with `pnl`; the by-hand halt it tripped, if any."""
        self._roll(day)
        self.day_realised += pnl
        self.realised += pnl
        self.peak = max(self.peak, self.realised)
        self.run = self.run + 1 if pnl < 0 else 0
        if not self.halted and self.run >= self.losers:
            self.halted = f"{self.run} losing closes in a row"
        if not self.halted and risk > 0 and self.peak - self.realised >= self.drawdown_r * risk:
            self.halted = f"realised {self.peak - self.realised:.2f} below its peak"
        return self.halted

    def refused(self, day: int) -> str:
        self._roll(day)
        self.rejected += 1
        if not self.halted and self.rejected >= self.rejects:
            self.halted = f"{self.rejected} orders refused today"
        return self.halted

    def blocks(self, floating: float, day: int, risk: float) -> str:
        """Why entries are stopped now, or ""; the day loss reads floating P&L too."""
        self._roll(day)
        if self.halted:
            return self.halted
        loss = -(self.day_realised + floating)
        if risk > 0 and loss >= self.day_loss_r * risk:
            return f"day loss {loss:.2f} is {loss / risk:.1f}R, limit {self.day_loss_r:g}R"
        return ""

    def state(self) -> bytes:
        return json.dumps(asdict(self)).encode()

    @classmethod
    def restore(cls, raw: bytes | None, **limits: float) -> Halt:
        """The cached state under these limits; the limits are config, never the cache's."""
        kept = json.loads(raw) if raw else {}
        state = {k: v for k, v in kept.items() if k not in limits}
        return cls(**limits, **state)
