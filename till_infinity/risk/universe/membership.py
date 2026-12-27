"""The active set, with hysteresis so an hourly rank wobble does not churn desks.

A coin joins at rank <= `top_n` while a seat is free. A member keeps its seat while
ranked <= `exit_rank`, leaving after `misses` scans outside it and `dwell_s` seated.
A pair the venue stopped listing leaves at once: nothing can be traded on it.
`top_n` 0 seats every passing coin, and a member then keeps its seat while it passes.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field


@dataclass
class Seat:
    since: float
    misses: int = 0


@dataclass
class Membership:
    top_n: int = 10
    #: 0 means 1.5 x `top_n`, rounded up.
    exit_rank: int = 0
    misses: int = 3
    dwell_s: float = 24 * 3600.0
    seats: dict[str, Seat] = field(default_factory=dict)

    @property
    def outside(self) -> int:
        """The rank a member must hold; 0 is any passing rank."""
        return self.exit_rank or math.ceil(1.5 * self.top_n)

    def step(self, ranks: dict[str, int], listed: set[str], now: float) -> tuple[list, list]:
        """Apply one scan; `ranks` holds passing coins only. Returns `(joined, left)`."""
        left = []
        for symbol, seat in list(self.seats.items()):
            if symbol not in listed:
                left.append(symbol)
                continue
            place = ranks.get(symbol, 0)
            if place > 0 and (place <= self.outside or not self.outside):
                seat.misses = 0
                continue
            seat.misses += 1
            if seat.misses >= self.misses and now - seat.since >= self.dwell_s:
                left.append(symbol)
        for symbol in left:
            del self.seats[symbol]
        joined = []
        for symbol, place in sorted(ranks.items(), key=lambda kv: kv[1]):
            if self.top_n > 0 and (len(self.seats) >= self.top_n or place > self.top_n):
                break
            if symbol not in self.seats:
                self.seats[symbol] = Seat(since=now)
                joined.append(symbol)
        return joined, left

    def evict(self, symbols: Iterable[str]) -> list[str]:
        """Take these seats now, whatever their misses and dwell; returns those that were held."""
        return [s for s in symbols if self.seats.pop(s, None) is not None]

    def dump(self) -> dict[str, dict[str, float]]:
        return {s: {"since": seat.since, "misses": seat.misses} for s, seat in self.seats.items()}

    def load(self, saved: dict) -> None:
        self.seats = {
            str(s): Seat(since=float(v.get("since", 0.0)), misses=int(v.get("misses", 0)))
            for s, v in (saved or {}).items()
        }
