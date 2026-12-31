"""`room`'s kill switches: `Halt` for its spot longs, `ShortSwitch` for its perp shorts.

Each counts only its own side's trades, never the account's, and keeps its state in
the node's cache so a restart does not lift it. The sides are switched apart because
their risk differs: the shorts' is correlation (27 open at once in November 2026).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field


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


DAY_MS = 86_400_000
STOP_ENTRIES = "stop entries"
FLATTEN = "flatten"


@dataclass(frozen=True, slots=True)
class ShortLimits:
    """The short side's switch. Starting values from `room-futures.md`'s sketch, unmeasured."""

    #: The short side's budget in the settle coin; drawdown and day loss count from it.
    capital: float = 1_000.0
    #: Realised and floating loss over the UTC day, as a share of `capital`. 0 is off.
    day_loss: float = 0.05
    #: Below the short side's own equity peak by this share. 0 is off.
    drawdown: float = 0.25
    #: Consecutive closed losers. 0 is off.
    losers: int = 6
    #: The open shorts' floating loss together, in R of one call's risk. 0 is off.
    squeeze_r: float = 4.0
    #: Venue rejects and denials of an entry, leverage refusals included. 0 is off.
    rejects: int = 3


#: Trip name -> (action, reset). Only the day's loss lifts by itself.
SHORT_TRIPS = {
    "day_loss": (STOP_ENTRIES, "at the UTC day's turn"),
    "drawdown": (FLATTEN, "by hand"),
    "squeeze": (FLATTEN, "by hand"),
    "losers": (STOP_ENTRIES, "by hand"),
    "rejects": (STOP_ENTRIES, "by hand"),
}


@dataclass(slots=True)
class ShortSwitch:
    """The short side's kill switch, over its own positions only, kept in the node's cache."""

    limits: ShortLimits
    peak: float = 0.0
    day: int = -1
    day_start: float = 0.0
    run: int = 0
    rejected: int = 0
    realised: float = 0.0
    tripped: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.peak = self.peak or self.limits.capital

    def equity(self, open_pnl: float) -> float:
        return self.limits.capital + self.realised + open_pnl

    def _trip(self, name: str, reading: str) -> list[str]:
        if name in self.tripped:
            return []
        self.tripped[name] = reading
        return [name]

    def on_mark(self, open_pnl: float, open_r: float, now_ms: int) -> list[str]:
        """The trips this mark fires, once each. `open_r` is the open shorts' P&L in R."""
        lim, out = self.limits, []
        equity = self.equity(open_pnl)
        today = now_ms // DAY_MS
        if today != self.day:
            self.day, self.day_start = today, equity
            self.tripped.pop("day_loss", None)
        self.peak = max(self.peak, equity)
        lost = self.day_start - equity
        if lim.day_loss and lost >= lim.day_loss * lim.capital:
            out += self._trip(
                "day_loss", f"day loss {lost:.2f} >= {lim.day_loss:.0%} of {lim.capital:g}"
            )
        if lim.drawdown and equity <= self.peak * (1 - lim.drawdown):
            out += self._trip(
                "drawdown",
                f"equity {equity:.2f} is {1 - equity / self.peak:.1%} below {self.peak:.2f}",
            )
        if lim.squeeze_r and open_r <= -lim.squeeze_r:
            out += self._trip("squeeze", f"open shorts at {open_r:+.2f}R together")
        return out

    def on_close(self, pnl: float) -> list[str]:
        self.realised += pnl
        self.run = self.run + 1 if pnl < 0 else 0
        if self.limits.losers and self.run >= self.limits.losers:
            return self._trip("losers", f"{self.run} losers in a row")
        return []

    def on_reject(self, why: str) -> list[str]:
        self.rejected += 1
        if self.limits.rejects and self.rejected >= self.limits.rejects:
            return self._trip("rejects", f"{self.rejected} rejects, last: {why}")
        return []

    def blocks_entry(self) -> str:
        """The first trip in force as `name: reading`; empty when entries may go."""
        for name, reading in self.tripped.items():
            return f"{name}: {reading}"
        return ""

    @property
    def must_flatten(self) -> bool:
        return any(SHORT_TRIPS[n][0] == FLATTEN for n in self.tripped)

    def resume(self) -> list[str]:
        """The operator's reset: hand-reset trips lift, the peak restarts, the counts restart."""
        lifted = [n for n in self.tripped if SHORT_TRIPS[n][1] == "by hand"]
        for n in lifted:
            del self.tripped[n]
        self.peak = self.limits.capital + self.realised
        self.run = self.rejected = 0
        return lifted

    def state(self) -> bytes:
        keep = ("peak", "day", "day_start", "run", "rejected", "realised", "tripped")
        return json.dumps(
            {"capital": self.limits.capital, **{k: getattr(self, k) for k in keep}}
        ).encode()

    def restore(self, raw: bytes | None) -> None:
        if not raw:
            return
        kept = json.loads(raw)
        self.peak = float(kept.get("peak") or self.limits.capital)
        self.day = int(kept.get("day", -1))
        self.day_start = float(kept.get("day_start", 0.0))
        self.run = int(kept.get("run", 0))
        self.rejected = int(kept.get("rejected", 0))
        self.realised = float(kept.get("realised", 0.0))
        self.tripped = {str(k): str(v) for k, v in (kept.get("tripped") or {}).items()}
        # `peak` and `day_start` are equities, so they move with the capital they were saved
        # at; a state saved with no capital restarts the day rather than read a false gain.
        if "capital" in kept:
            moved = self.limits.capital - float(kept["capital"])
            self.peak += moved
            self.day_start += moved
        else:
            self.day = -1
