"""Head and shoulders and its inverse, emitted on the close that breaks the neckline.

`strategies/head_shoulders.py` trades this class and `quant-research` measured it. A pivot is
`utils.fractals.extreme`, known `reach` bars after it printed; a break before the right
shoulder was knowable is counted `late` and never emitted.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from ..utils.fractals import extreme

#: Bars each side of a pivot, and so the bars a right shoulder is old when it is known.
REACH = 5

#: "At or around the same area": the shoulders' gap as a share of the head's height.
TOLERANCE = 0.25

#: A session gap larger than this share of the height inside a pattern makes it a gap, not a leg.
GAP_SHARE = 0.25

#: Underlyings that close for the weekend while their Bybit and Binance perps keep quoting: Bybit
#: gold's 15m range there is 0.2-0.3 of a weekday's, so those bars are not legs.
WEEKDAY_UNDERLYINGS = frozenset(
    {"XAU", "XAG", "XPT", "XPD", "COPPER", "XCU", "CL", "BZ", "NATGAS"}
    | {"EURUSD", "GBPUSD", "USDJPY", "USDBRL"}
)

COUNTS = ("armed", "late", "gapped", "failed", "expired", "replaced", "gap_break", "breaks")


@dataclass(frozen=True, slots=True)
class Pivot:
    #: +1 a high, -1 a low.
    kind: int
    price: float
    #: Bar index of the extreme itself, not of its confirmation.
    at: int


@dataclass(frozen=True, slots=True)
class Pattern:
    """One break. `side` is the trade's: -1 for a top, +1 for an inverse."""

    side: int
    at: int
    #: The neckline at the breaking bar, which is where `target` is measured from.
    neckline: float
    head: float
    shoulder: float
    left: float
    #: Head to the neckline at the head's bar, in price, always positive.
    height: float
    #: The neckline's slope in price per bar, to evaluate it at a later bar.
    slope: float
    start: int
    span: int

    @property
    def target(self) -> float:
        return self.neckline + self.side * self.height

    def line(self, at: int) -> float:
        return self.neckline + self.slope * (at - self.at)


@dataclass(slots=True)
class _Armed:
    side: int
    head: Pivot
    shoulder: Pivot
    left: Pivot
    anchor: Pivot
    slope: float
    height: float
    expires: int

    def line(self, at: int) -> float:
        return self.anchor.price + self.slope * (at - self.anchor.at)


@dataclass(slots=True)
class Shoulders:
    """Fed closed bars in order; `update` returns the patterns that broke on this close."""

    reach: int = REACH
    tolerance: float = TOLERANCE
    gap_share: float = GAP_SHARE
    bars: int = 0
    #: |open - previous close| on bars that opened after a closed session, by bar index.
    gaps: dict[int, float] = field(default_factory=dict)
    window: deque[tuple[float, float, float]] = field(default_factory=deque)
    pivots: deque[Pivot] = field(default_factory=lambda: deque(maxlen=8))
    armed: dict[int, _Armed] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(COUNTS, 0))

    def __post_init__(self) -> None:
        if self.reach < 1 or not self.tolerance > 0:
            raise ValueError(f"reach {self.reach} and tolerance {self.tolerance} must be > 0")
        self.window = deque(self.window, maxlen=2 * self.reach + 1)

    def update(self, high: float, low: float, close: float, gap: float = 0.0) -> list[Pattern]:
        """`gap` is open minus the previous close on the first bar after a closed session, and
        zero otherwise; closed-session bars themselves are never passed in."""
        opened = self.window[-1][2] + gap if self.window else close
        self.window.append((high, low, close))
        now = self.bars
        self.bars += 1
        if gap:
            self.gaps[now] = abs(gap)
        found = self._resolve(now, high, low, close, opened if gap else None)
        self._confirm(now)
        return found

    def _resolve(
        self, now: int, high: float, low: float, close: float, opened: float | None
    ) -> list[Pattern]:
        """A shoulder taken out fails the pattern before a close beyond the neckline breaks it."""
        found = []
        for side, armed in list(self.armed.items()):
            through = high > armed.shoulder.price if side < 0 else low < armed.shoulder.price
            if through:
                self._drop(side, "failed")
            elif opened is not None and side * (opened - armed.line(now)) > 0:
                self._drop(side, "gap_break")
            elif side * (close - armed.line(now)) > 0:
                del self.armed[side]
                self.counts["breaks"] += 1
                found.append(_pattern(armed, now))
            elif now >= armed.expires:
                self._drop(side, "expired")
        return found

    def _drop(self, side: int, why: str) -> None:
        del self.armed[side]
        self.counts[why] += 1

    def _confirm(self, now: int) -> None:
        if len(self.window) < 2 * self.reach + 1:
            return
        at = now - self.reach
        highs = [bar[0] for bar in self.window]
        lows = [bar[1] for bar in self.window]
        found = [
            Pivot(kind, price, at)
            for kind, price in (
                (1, extreme(highs, self.reach, self.reach, high=True)),
                (-1, extreme(lows, self.reach, self.reach, high=False)),
            )
            if price is not None
        ]
        if len(found) == 2 and self.pivots and self.pivots[-1].kind == 1:
            found.reverse()
        for pivot in found:
            if self._fold(pivot):
                self._arm(now)

    def _fold(self, pivot: Pivot) -> bool:
        """Alternate highs and lows: a same-kind pivot replaces the last only if it extends it."""
        if self.pivots and self.pivots[-1].kind == pivot.kind:
            if pivot.kind * (pivot.price - self.pivots[-1].price) <= 0:
                return False
            self.pivots.pop()
        self.pivots.append(pivot)
        return True

    def _arm(self, now: int) -> None:
        if len(self.pivots) < 6:
            return
        base, left, first, head, second, right = list(self.pivots)[-6:]
        side = -right.kind
        top = self._shape(left, head, right)
        if top is None:
            return
        slope = (second.price - first.price) / (second.at - first.at)
        height = right.kind * (top.price - (first.price + slope * (top.at - first.at)))
        rose = all(right.kind * (p.price - base.price) > 0 for p in (first, second))
        clear = all(
            right.kind * (p.price - first.price - slope * (p.at - first.at)) > 0
            for p in (left, right)
        )
        if not (height > 0 and rose and clear and self._level(left, right, height)):
            return
        self.gaps = {at: g for at, g in self.gaps.items() if at >= self.pivots[0].at}
        if any(g > self.gap_share * height for at, g in self.gaps.items() if at > left.at):
            self.counts["gapped"] += 1
            return
        if side in self.armed:
            self.counts["replaced"] += 1
        armed = _Armed(side, top, right, left, first, slope, height, now + right.at - left.at)
        since = list(self.window)[-self.reach :]
        if any(side * (c - armed.line(right.at + 1 + i)) > 0 for i, (_, _, c) in enumerate(since)):
            self.counts["late"] += 1
            self.armed.pop(side, None)
            return
        self.armed[side] = armed
        self.counts["armed"] += 1

    def _shape(self, left: Pivot, middle: Pivot, right: Pivot) -> Pivot | None:
        """The head: the middle extreme beyond both shoulders. Overridden by a placebo."""
        beyond = all(middle.kind * (middle.price - p.price) > 0 for p in (left, right))
        return middle if beyond else None

    def _level(self, left: Pivot, right: Pivot, height: float) -> bool:
        return abs(right.price - left.price) <= self.tolerance * height


def _pattern(armed: _Armed, now: int) -> Pattern:
    return Pattern(
        side=armed.side,
        at=now,
        neckline=armed.line(now),
        head=armed.head.price,
        shoulder=armed.shoulder.price,
        left=armed.left.price,
        height=armed.height,
        slope=armed.slope,
        start=armed.left.at,
        span=armed.shoulder.at - armed.left.at,
    )


def weekend(open_ms: int) -> bool:
    """Whether a bar opening at `open_ms` (UTC epoch ms) falls in Fri 21:00 to Sun 22:00 UTC."""
    day, hour = (open_ms // 86_400_000 + 3) % 7, (open_ms // 3_600_000) % 24
    return (day == 4 and hour >= 21) or day == 5 or (day == 6 and hour < 22)


def weekday_underlying(symbol: str) -> bool:
    """`XAUUSDT-LINEAR`, `CLUSDT-PERP`, `EURUSDUSDT`: an underlying that keeps weekday hours."""
    symbol = symbol.split("-", maxsplit=1)[0]
    for quote in ("USDT", "USDC"):
        if symbol.endswith(quote):
            return symbol.removesuffix(quote) in WEEKDAY_UNDERLYINGS
    return False
