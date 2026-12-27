"""The `m15` book's kill switch, over the family's own positions and nothing else.

Each condition names its action and its reset. The day's loss stops entries and lifts at
00:00 UTC; the drawdown flattens, and it and the losing run reset by hand only. Stale bars
stop entries while they are stale. The state lives in the node's cache, so a restart does
not lift a halt.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

DAY_S = 86_400
#: The family's strategy ids start with this: `M15-<desk tag>`.
FAMILY = "M15-"
#: The stored record's shape. A record of another version, or missing `realised`, is not
#: guessed at: it stops entries until an operator resumes.
VERSION = 2
STOP = "stop_entries"
FLATTEN = "flatten"


def in_book(strategy_id: str) -> bool:
    """Whether a position belongs to this book; another rule's loss must not halt it."""
    return strategy_id.startswith(FAMILY)


@dataclass(frozen=True, slots=True)
class Limits:
    #: The book's budget in the account currency; every fraction below is of it.
    capital: float
    #: Realised plus floating loss since 00:00 UTC. Stops entries; lifts at the day boundary.
    day_loss: float = 0.02
    #: Below the book's own equity peak. Flattens; by hand only.
    drawdown: float = 0.06
    #: Consecutive losing closes. Stops entries; by hand only.
    losers: int = 5
    #: Seconds without a closed bar on a desk's feed. Stops that desk's entries while stale.
    stale_s: int = 1_800


@dataclass(slots=True)
class Halt:
    limits: Limits
    peak: float = 0.0
    day: int = -1
    day_start: float = 0.0
    run: int = 0
    #: Closed P&L in the account currency, summed from close events rather than read off
    #: `cache.positions()`, where a netting position that reopens drops its last loss.
    realised: float = 0.0
    #: The latched reason and its action; empty while the book may trade.
    halted: str = ""
    action: str = ""
    #: Stops entries until `resume`, whatever else lifts: an unpriced close or an unreadable
    #: stored record, where the book's loss is not known.
    manual: str = ""
    seen: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.peak = self.peak or self.limits.capital

    def closed(self, key: str, pnl: float) -> None:
        """One close, `pnl` in the account currency. `key` is the position id and the close's
        time: a netting id closes once per cycle, and a replayed event must count once."""
        if key in self.seen:
            return
        self.seen.add(key)
        self.realised += pnl
        self.run = self.run + 1 if pnl < 0 else 0

    def check(self, now_s: int, realised: float, floating: float) -> tuple[str, str]:
        """`(action, reason)` binding now; `("", "")` while the book may trade.

        `realised` is the book's closed P&L since it started; `floating` its open P&L.
        """
        lim = self.limits
        equity = lim.capital + realised + floating
        day = now_s // DAY_S
        if day != self.day:
            self.day, self.day_start = day, equity
            if self.action == STOP and self.halted.startswith("day loss"):
                self.halted = self.action = ""
        self.peak = max(self.peak, equity)
        if self.action != FLATTEN and equity <= self.peak * (1.0 - lim.drawdown):
            self._latch(
                FLATTEN,
                f"drawdown: equity {equity:.2f} is "
                f"{1 - equity / self.peak:.1%} below its peak {self.peak:.2f}",
            )
        elif not self.halted:
            if self.day_start - equity >= lim.day_loss * lim.capital:
                self._latch(
                    STOP,
                    f"day loss {self.day_start - equity:.2f} at or past "
                    f"{lim.day_loss:.1%} of {lim.capital:.2f}",
                )
            elif lim.losers and self.run >= lim.losers:
                self._latch(STOP, f"losing run of {self.run}")
        if self.action:
            return self.action, self.halted
        if self.manual:
            return STOP, self.manual
        return "", ""

    def stale(self, now_s: int, last_bar_s: int) -> str:
        """Why a desk must not enter on a stale feed; not latched, it clears with fresh bars."""
        age = now_s - last_bar_s
        return f"no closed bar for {age}s" if age > self.limits.stale_s else ""

    def _latch(self, action: str, reason: str) -> None:
        self.action, self.halted = action, reason

    def unpriced(self, what: str) -> None:
        """A close the account currency cannot price: its loss is unknown, so entries stop
        until an operator resumes."""
        self.manual = self.manual or f"unpriced {what}"

    def resume(self, realised: float) -> None:
        """The operator's reset, stating the book's closed P&L: the peak restarts from it."""
        self.realised = realised
        self.halted = self.action = self.manual = ""
        self.run = 0
        self.peak = self.limits.capital + realised

    def state(self) -> bytes:
        return json.dumps(
            {
                "version": VERSION,
                "peak": self.peak,
                "day": self.day,
                "day_start": self.day_start,
                "run": self.run,
                "realised": self.realised,
                "halted": self.halted,
                "action": self.action,
                "manual": self.manual,
                "seen": sorted(self.seen),
            }
        ).encode()

    def restore(self, raw: bytes | None) -> None:
        if not raw:
            return
        kept = json.loads(raw)
        if kept.get("version") != VERSION or "realised" not in kept:
            self.manual = f"stored halt state version {kept.get('version')} is unreadable"
            return
        self.peak = float(kept.get("peak") or self.limits.capital)
        self.day = int(kept.get("day", -1))
        self.day_start = float(kept.get("day_start", 0.0))
        self.run = int(kept.get("run", 0))
        self.realised = float(kept.get("realised", 0.0))
        self.halted = str(kept.get("halted") or "")
        self.action = str(kept.get("action") or "")
        self.manual = str(kept.get("manual") or "")
        self.seen = set(kept.get("seen") or ())
