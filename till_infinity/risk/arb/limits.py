"""The arbitrage family's admission checks and its kill switch, pure over what it is handed.

`admit` returns why a cycle may not be sent, or "". `settle` books a finished one: losses
in a row, one slippage past the limit or the day's loss at its cap halt the family until
`resume`, and the halt survives a restart through `state`/`restore`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field

DAY_MS = 86_400_000


@dataclass(frozen=True, slots=True)
class Limits:
    #: In the start asset of the cycle, which the strategy keeps to a stable coin.
    max_cycle_notional: float = 50.0
    #: Orders working at once, the cycle's own legs included.
    max_open_legs: int = 6
    #: A leg not done this long after it was sent is cancelled and its residual unwound.
    unwind_deadline_ms: int = 2_000
    #: A book older than this at decision time is absent.
    stale_ms: int = 500
    #: Halts after this many cycles in a row that lost; 0 is off.
    max_consecutive_losses: int = 3
    #: Halts once a cycle's realised edge falls this far below the edge it was sent on.
    max_slippage: float = 0.003
    #: Halts for the rest of the UTC day once the day's realised loss reaches this; 0 is off.
    daily_loss: float = 10.0
    #: Refuses while the measured order round trip is slower than this; 0 is off.
    latency_budget_ms: int = 300
    #: A cycle paying more is refused: across venues it is a ticker two tokens share or a
    #: coin whose transfers are closed, which no inventory can be rebalanced into.
    max_edge: float = 0.02
    #: `node -> (low, high)` holdings a cycle may not push a node outside.
    bands: Mapping[str, tuple[float, float]] = field(default_factory=dict)


def parse_bands(text: str) -> dict[str, tuple[float, float]]:
    """`USDT@BINANCE=20:200,BTC@BYBIT=0:0.01` into bands; a malformed entry raises."""
    out: dict[str, tuple[float, float]] = {}
    for raw in text.replace(";", ",").split(","):
        part = raw.strip()
        if not part:
            continue
        name, _, span = part.partition("=")
        lo, _, hi = span.partition(":")
        out[name.strip()] = (float(lo), float(hi))
    return out


@dataclass(slots=True)
class Risk:
    limits: Limits
    losses_in_row: int = 0
    day: int = -1
    day_pnl: float = 0.0
    #: Holds until `resume`: losses in a row, slippage, a residual, a stray fill.
    halted: str = ""
    #: The day's loss cap; lifts by itself at the next UTC day, and only it does.
    day_halt: str = ""
    cycles: int = 0

    @property
    def reason(self) -> str:
        """Every halt in force, the one that needs an operator first."""
        return "; ".join(r for r in (self.halted, self.day_halt) if r)

    def _roll(self, now_ms: int) -> None:
        today = now_ms // DAY_MS
        if today != self.day:
            self.day, self.day_pnl, self.day_halt = today, 0.0, ""

    def _day_cap(self) -> str:
        lim = self.limits
        if lim.daily_loss and self.day_pnl <= -lim.daily_loss and not self.day_halt:
            self.day_halt = f"day loss {self.day_pnl:.4g} at the cap {lim.daily_loss:.4g}"
            return self.day_halt
        return ""

    def admit(  # noqa: PLR0911 - one return per check, in the order they are read
        self,
        *,
        now_ms: int,
        notional: float,
        edge: float,
        book_ages_ms: Mapping[str, int],
        legs: int,
        open_legs: int,
        holdings: Mapping[str, float],
        spend: Mapping[str, float],
        change: Mapping[str, float],
        latency_ms: float | None,
        unwindable: bool = True,
    ) -> str:
        """Why this cycle may not be sent now, or "" when it may."""
        self._roll(now_ms)
        lim = self.limits
        if self.reason:
            return f"halted: {self.reason}"
        if lim.max_edge and edge > lim.max_edge:
            return f"edge {edge:.2%} over {lim.max_edge:.2%}: not a price, a name or a closed door"
        if notional > lim.max_cycle_notional * (1 + 1e-9):
            return f"notional {notional:.4g} over the cycle cap {lim.max_cycle_notional:.4g}"
        for book, age in book_ages_ms.items():
            if lim.stale_ms and age > lim.stale_ms:
                return f"book {book} is {age} ms old, over {lim.stale_ms}"
        if open_legs + legs > lim.max_open_legs:
            return f"{open_legs} legs working and {legs} more is over {lim.max_open_legs}"
        if lim.latency_budget_ms:
            if latency_ms is None:
                return "no order round trip measured yet"
            if latency_ms > lim.latency_budget_ms:
                return f"order round trip {latency_ms:.0f} ms over {lim.latency_budget_ms}"
        if not unwindable:
            return "a node on the cycle has no market back to a home asset"
        # Legs go out together, so each node pays its leg from what it holds before any
        # other leg has paid in.
        for name, out in spend.items():
            have = holdings.get(name, 0.0)
            if out > have * (1 + 1e-9):
                return f"{name} holds {have:.6g}, its leg spends {out:.6g}"
        for name, delta in change.items():
            band = lim.bands.get(name)
            after = holdings.get(name, 0.0) + delta
            if band and not band[0] <= after <= band[1]:
                return f"{name} would hold {after:.6g}, outside {band[0]:.6g}..{band[1]:.6g}"
        return ""

    def settle(self, *, now_ms: int, pnl: float, expected_edge: float, realised_edge: float) -> str:
        """Book one finished cycle; returns the halts it triggers, or ""."""
        self._roll(now_ms)
        lim = self.limits
        self.cycles += 1
        self.day_pnl += pnl
        self.losses_in_row = self.losses_in_row + 1 if pnl < 0 else 0
        fired = ""
        if lim.max_consecutive_losses and self.losses_in_row >= lim.max_consecutive_losses:
            fired = self.halt(f"{self.losses_in_row} losing cycles in a row")
        elif lim.max_slippage and expected_edge - realised_edge > lim.max_slippage:
            fired = self.halt(
                f"slippage {expected_edge - realised_edge:.4%} over {lim.max_slippage:.4%}"
            )
        day = self._day_cap()
        return "; ".join(r for r in (fired, day) if r)

    def halt(self, reason: str) -> str:
        """A halt that holds until `resume`, whatever day halt is also in force; a second
        reason joins the first. Returns the reason added."""
        self.halted = f"{self.halted}; {reason}" if self.halted else reason
        return reason

    def book(self, *, now_ms: int, pnl: float) -> str:
        """A late fill's home result, after its cycle settled; it counts toward the day."""
        self._roll(now_ms)
        self.day_pnl += pnl
        return self._day_cap()

    def resume(self) -> None:
        self.halted = ""
        self.losses_in_row = 0

    def state(self) -> bytes:
        return json.dumps(
            {
                "halted": self.halted,
                "day_halt": self.day_halt,
                "losses_in_row": self.losses_in_row,
                "day": self.day,
                "day_pnl": self.day_pnl,
            }
        ).encode()

    def restore(self, raw: bytes | None) -> None:
        if not raw:
            return
        kept = json.loads(raw)
        self.halted = str(kept.get("halted") or "")
        self.day_halt = str(kept.get("day_halt") or "")
        self.losses_in_row = int(kept.get("losses_in_row") or 0)
        self.day = int(kept.get("day", -1))
        self.day_pnl = float(kept.get("day_pnl") or 0.0)
