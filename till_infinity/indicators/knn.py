"""A k-nearest-neighbours vote on the next close's direction, from recent bars."""

from __future__ import annotations

import heapq
import math
import sys
from collections import Counter, deque
from collections.abc import Sequence
from typing import Any, Literal

from nautilus_trader.indicators.base import Indicator

Distance = Literal["euclidean", "manhattan", "cosine"]
Scaling = Literal["std", "none", "minmax01", "minmax11"]
Source = Literal["hlc3", "ohlc4", "close", "candle"]

_EPS = sys.float_info.epsilon


def distance(u: Sequence[float], v: Sequence[float], kind: Distance = "euclidean") -> float:
    if kind == "euclidean":
        return math.dist(u, v)
    if kind == "manhattan":
        return sum(abs(a - b) for a, b in zip(u, v, strict=True))
    norms = math.sqrt(sum(a * a for a in u)) * math.sqrt(sum(b * b for b in v))
    return 1.0 - sum(a * b for a, b in zip(u, v, strict=True)) / (norms or _EPS)


def classify(
    rows: Sequence[Sequence[float]],
    labels: Sequence[int],
    query: Sequence[float],
    k: int,
    kind: Distance = "euclidean",
) -> int:
    """The modal label of the `k` rows nearest `query`.

    Equal distances go to the earlier row and equal counts to the lowest
    label, so with labels -1/0/+1 a tied vote reads down.
    """
    nearest = heapq.nsmallest(
        k, range(len(rows)), key=lambda i: (distance(query, rows[i], kind), i)
    )
    counts = Counter(labels[i] for i in nearest)
    top = max(counts.values())
    return min(label for label, n in counts.items() if n == top)


class _Scaler:
    """Per-column statistics over every row fitted since reset, not only the window."""

    def __init__(self, kind: Scaling) -> None:
        self.kind = kind
        self.reset()

    def reset(self) -> None:
        self.count = 0
        self.mean: list[float] = []
        self.squares: list[float] = []
        self.low: list[float] = []
        self.high: list[float] = []

    def fit(self, row: Sequence[float]) -> None:
        if not self.count:
            n = len(row)
            self.mean, self.squares = [0.0] * n, [0.0] * n
            self.low, self.high = [math.inf] * n, [-math.inf] * n
        self.count += 1
        for j, x in enumerate(row):
            previous = self.mean[j]
            self.mean[j] += (x - previous) / self.count
            self.squares[j] += (x - previous) * (x - self.mean[j])
            self.low[j] = min(self.low[j], x)
            self.high[j] = max(self.high[j], x)

    def transform(self, rows: Sequence[Sequence[float]]) -> list[list[float]]:
        if self.kind == "none":
            return [list(row) for row in rows]
        if self.kind == "std":
            centres = self.mean
            widths = [math.sqrt(s / self.count) or _EPS for s in self.squares]
        else:
            centres = self.low
            widths = [(h - lo) or _EPS for h, lo in zip(self.high, self.low, strict=True)]
        out = [[(x - c) / w for x, c, w in zip(row, centres, widths, strict=True)] for row in rows]
        if self.kind == "minmax11":
            out = [[2.0 * x - 1.0 for x in row] for row in out]
        return out


def source_price(source: Source, open_: float, high: float, low: float, close: float) -> float:
    """The one price per bar whose log returns are the features; `candle` reads the close."""
    if source == "hlc3":
        return (high + low + close) / 3.0
    if source == "ohlc4":
        return (open_ + high + low + close) / 4.0
    return close


def agreement(vote: float, side: int) -> int | None:
    """+1 when `vote` is `side`, -1 against it; None for a 0 or `nan` vote, never 0."""
    if math.isnan(vote) or vote == 0.0:
        return None
    return 1 if vote == side else -1


class NearestNeighbours(Indicator):
    """Votes -1, 0 or +1 for the sign of the next close-to-close return; `nan` until warm.

    A vector is the last `lags` bars' log returns of `source`; `candle` adds each
    bar's log body and log wicks. Its label is the sign of the close return
    after it. The `window` most recent labelled vectors vote, after `scale`.
    """

    def __init__(
        self,
        k: int = 5,
        window: int = 1000,
        lags: int = 3,
        kind: Distance = "euclidean",
        scale: Scaling = "std",
        source: Source = "hlc3",
    ) -> None:
        if k < 1 or window < k or lags < 1:
            raise ValueError(
                f"need 1 <= k <= window and lags >= 1, got k={k} window={window} lags={lags}"
            )
        if kind not in ("euclidean", "manhattan", "cosine"):
            raise ValueError(f"unknown distance {kind!r}")
        if scale not in ("std", "none", "minmax01", "minmax11"):
            raise ValueError(f"unknown scaling {scale!r}")
        if source not in ("hlc3", "ohlc4", "close", "candle"):
            raise ValueError(f"unknown source {source!r}")
        super().__init__([k, window, lags, kind, scale, source])
        self.k, self.window, self.lags, self.kind, self.source = k, window, lags, kind, source
        self._scaler = _Scaler(scale)
        self._bars: deque[tuple[float, ...]] = deque(maxlen=lags)
        self._rows: list[tuple[float, ...]] = []
        self._labels: list[int] = []
        self._fitted = 0
        self._last: tuple[float, float] | None = None
        self.value = math.nan

    @property
    def features(self) -> tuple[float, ...]:
        """The unscaled vector ending at the latest bar, oldest bar first; empty until full."""
        if len(self._bars) < self.lags:
            return ()
        return tuple(x for bar in self._bars for x in bar)

    def handle_bar(self, bar: Any) -> None:
        self.update_raw(float(bar.open), float(bar.high), float(bar.low), float(bar.close))

    def update_raw(self, open_: float, high: float, low: float, close: float) -> None:
        price = source_price(self.source, open_, high, low, close)
        previous, self._last = self._last, (price, close)
        if previous is None or min(previous) <= 0.0 or min(open_, high, low, close) <= 0.0:
            return
        self._set_has_inputs(True)
        # Labelled on the close whatever the source: the next change of an
        # averaged price shares this bar's part of the average, so is partly known.
        move = math.log(close / previous[1])
        # The vector ending at the previous bar learns its label only now; the
        # vector ending here is queried unlabelled and joins on the next bar.
        if len(self._bars) == self.lags:
            self._fit(self.features, (move > 0.0) - (move < 0.0))
        bar = (math.log(price / previous[0]),)
        if self.source == "candle":
            top, bottom = max(open_, close), min(open_, close)
            bar += (math.log(close / open_), math.log(high / top), math.log(bottom / low))
        self._bars.append(bar)
        if len(self._rows) < self.k or len(self._bars) < self.lags:
            return
        query, *rows = self._scaler.transform([self.features, *self._rows])
        self.value = float(classify(rows, self._labels, query, self.k, self.kind))
        self._set_initialized(True)

    def _fit(self, row: tuple[float, ...], label: int) -> None:
        self._scaler.fit(row)
        slot = self._fitted % self.window
        if slot == len(self._rows):
            self._rows.append(row)
            self._labels.append(label)
        else:
            self._rows[slot], self._labels[slot] = row, label
        self._fitted += 1

    def _reset(self) -> None:
        self._scaler.reset()
        self._bars.clear()
        self._rows.clear()
        self._labels.clear()
        self._fitted = 0
        self._last = None
        self.value = math.nan
