"""`trading_times` as per-underlying sessions for one UTC date.

`times.open` and `times.close` are parallel lists of `HH:MM:SS`, UTC. `--`
means closed all day and `23:59:59` means open to the end of it. The inner
keys are stated in the field's description, not its schema.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

DAY = 86_400
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _seconds(text: str) -> int:
    h, m, s = (int(part) for part in text.split(":"))
    return DAY if (h, m, s) == (23, 59, 59) else h * 3600 + m * 60 + s


@dataclass(frozen=True)
class Hours:
    sessions: tuple[tuple[int, int], ...]
    days: frozenset[str]

    def open_at(self, when: datetime) -> bool:
        """`when` must be UTC and on the date these hours were fetched for."""
        if self.days and _WEEKDAYS[when.weekday()] not in self.days:
            return False
        second = when.hour * 3600 + when.minute * 60 + when.second
        return any(start <= second < end for start, end in self.sessions)


def market_hours(trading_times: dict[str, Any]) -> dict[str, Hours]:
    hours: dict[str, Hours] = {}
    for market in trading_times.get("markets", []):
        for submarket in market.get("submarkets", []):
            for symbol in submarket.get("symbols", []):
                underlying = symbol.get("underlying_symbol") or symbol.get("symbol")
                times = symbol.get("times") or {}
                opens = [t for t in times.get("open", []) if t != "--"]
                closes = [t for t in times.get("close", []) if t != "--"]
                sessions = tuple(
                    (_seconds(o), _seconds(c)) for o, c in zip(opens, closes, strict=False)
                )
                hours[underlying] = Hours(sessions, frozenset(symbol.get("trading_days") or ()))
    return hours
