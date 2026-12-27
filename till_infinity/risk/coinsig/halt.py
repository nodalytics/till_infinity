"""The `coinsig` book's kill switch: its own positions only, every threshold in `Limits`.

Each trip names its action and its reset. `day_loss` stops entries and lifts at the UTC day's
turn; `drawdown` flattens; `losers`, `rejects` and `exposure` stop entries. Those four reset by
hand only, and the state is kept in the node's cache so a restart does not lift them.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

DAY_MS = 86_400_000
STOP_ENTRIES = "stop entries"
FLATTEN = "flatten"


@dataclass(frozen=True, slots=True)
class Limits:
    #: The book's budget in the quote currency; the drawdown counts from it and its peak.
    capital: float = 500.0
    #: Realised and floating loss over the UTC day, as a share of `capital`. 0 is off.
    day_loss: float = 0.03
    #: Below the book's own equity peak by this share. 0 is off.
    drawdown: float = 0.15
    #: Consecutive closed losers. 0 is off.
    losers: int = 6
    #: Venue rejects since the last resume. 0 is off.
    rejects: int = 3
    #: Open notional as a share of `capital`. 0 is off.
    exposure: float = 1.0
    #: Seconds without a closed bar on any held coin before entries stop. 0 is off.
    stale_s: float = 7_200.0


#: Trip name -> (action, reset).
TRIPS = {
    "day_loss": (STOP_ENTRIES, "at the UTC day's turn"),
    "drawdown": (FLATTEN, "by hand"),
    "losers": (STOP_ENTRIES, "by hand"),
    "rejects": (STOP_ENTRIES, "by hand"),
    "exposure": (STOP_ENTRIES, "by hand"),
}


@dataclass(slots=True)
class BookHalt:
    limits: Limits
    peak: float = 0.0
    day: int = -1
    day_start: float = 0.0
    run: int = 0
    rejected: int = 0
    #: Closed P&L of every `coinsig` position, summed as each closes; positions in the cache
    #: are not the record, because a netting venue reuses a closed position's id on reopening.
    realised: float = 0.0
    #: Trip name -> the reading that tripped it.
    tripped: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.peak = self.peak or self.limits.capital

    def equity(self, open_pnl: float) -> float:
        """Budget plus this book's closed P&L plus its open positions marked to market."""
        return self.limits.capital + self.realised + open_pnl

    def _trip(self, name: str, reading: str) -> list[str]:
        if name in self.tripped:
            return []
        self.tripped[name] = reading
        return [name]

    def on_equity(self, equity: float, now_ms: int, open_notional: float = 0.0) -> list[str]:
        """The trips this mark fires, once each."""
        lim, out = self.limits, []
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
        if lim.exposure and open_notional > lim.exposure * lim.capital:
            out += self._trip(
                "exposure", f"open {open_notional:.2f} > {lim.exposure:g} x {lim.capital:g}"
            )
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

    def stale(self, last_bar_ms: int, now_ms: int) -> bool:
        """No closed bar inside `stale_s`: entries wait, and it clears when bars return."""
        return bool(self.limits.stale_s) and now_ms - last_bar_ms > self.limits.stale_s * 1000

    def blocks_entry(self) -> str:
        """The first trip that stops entries, as `name: reading`; empty when entries may go."""
        for name, reading in self.tripped.items():
            return f"{name}: {reading}"
        return ""

    @property
    def must_flatten(self) -> bool:
        return any(TRIPS[n][0] == FLATTEN for n in self.tripped)

    def resume(self) -> list[str]:
        """The operator's reset: every hand-reset trip lifts, the peak restarts from the budget
        plus closed P&L, and the losers and rejects counts restart."""
        lifted = [n for n in self.tripped if TRIPS[n][1] == "by hand"]
        for n in lifted:
            del self.tripped[n]
        self.peak = self.limits.capital + self.realised
        self.run = self.rejected = 0
        return lifted

    def state(self) -> bytes:
        keep = ("peak", "day", "day_start", "run", "rejected", "realised", "tripped")
        return json.dumps({k: getattr(self, k) for k in keep}).encode()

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
