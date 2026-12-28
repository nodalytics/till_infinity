"""The `upbit_listing` book's kill switch, over its own events only.

The numbers are the pre-registration's, quant-research
`research/specs/2026-12-28-upbit-listing-short.md`; changing one is a new registration, not
an edit. The loss halt resets by hand only: delete `HALT_KEY` from the node's cache and restart.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS

HALT_KEY = "upbit_listing:halt"
#: A position's price, funding and hedge loss, over its coin notional, that flattens it.
EVENT_BOUND = -1.0
#: Realised and floating loss over `LOSS_WINDOW_MS`, over sleeve equity, that stops entries.
LOSS_LIMIT = -0.03
LOSS_WINDOW_MS = 90 * DAY_MS
MAX_OPEN = 6
#: The market list, a perp's bars or its funding read older than this at the entry close.
STALE_MS = 2 * HOUR_MS
FEEDS = ("upbit", "bars", "funding")


def bound_hit(pnl: float, notional: float) -> bool:
    """Whether an event's marked loss reached `EVENT_BOUND` of its coin notional."""
    return notional > 0 and pnl / notional <= EVENT_BOUND


def stale(ages_ms: dict[str, float | None]) -> tuple[str, str]:
    """The first feed past `STALE_MS` as `(stale_<feed>, reading)`; None is never read."""
    for feed in FEEDS:
        if feed not in ages_ms:
            continue
        age = ages_ms[feed]
        if age is None:
            return f"stale_{feed}", "never read"
        if age > STALE_MS:
            return f"stale_{feed}", f"{age / HOUR_MS:.2f}h old"
    return "", ""


@dataclass(slots=True)
class Switch:
    """Closed P&L inside the window, and the halt; `since_ms` is where a hand reset restarts it."""

    since_ms: int = 0
    closes: list[tuple[int, float]] = field(default_factory=list)
    halted: str = ""

    def loss(self, floating: float, now_ms: int) -> float:
        start = max(self.since_ms, now_ms - LOSS_WINDOW_MS)
        return sum(p for t, p in self.closes if t >= start) + floating

    def closed(self, pnl: float, now_ms: int) -> None:
        self.closes.append((now_ms, pnl))
        cut = now_ms - LOSS_WINDOW_MS
        self.closes = [(t, p) for t, p in self.closes if t >= cut]

    def check(self, floating: float, equity: float, now_ms: int) -> str:
        """The halt's reading the first time it trips; empty while it holds or once halted."""
        if self.halted or equity <= 0:
            return ""
        loss = self.loss(floating, now_ms)
        if loss <= LOSS_LIMIT * equity:
            self.halted = f"90-day loss {loss:.2f} is {loss / equity:.2%} of equity {equity:.2f}"
            return self.halted
        return ""

    def blocks(self, open_events: int) -> tuple[str, str]:
        """Why the next listing is declined, `(reason, reading)`, or ("", "")."""
        if self.halted:
            return "book_halt", self.halted
        if open_events >= MAX_OPEN:
            return "max_open", f"{open_events} open of {MAX_OPEN}"
        return "", ""

    def state(self) -> bytes:
        return json.dumps(
            {"since_ms": self.since_ms, "closes": self.closes, "halted": self.halted}
        ).encode()

    @classmethod
    def restore(cls, raw: bytes | None, now_ms: int) -> Switch:
        """The cached switch; none cached starts the window at `now_ms`, unhalted."""
        if not raw:
            return cls(since_ms=now_ms)
        kept = json.loads(raw)
        return cls(
            since_ms=int(kept.get("since_ms") or now_ms),
            closes=[(int(t), float(p)) for t, p in kept.get("closes") or ()],
            halted=str(kept.get("halted") or ""),
        )
