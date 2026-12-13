"""VPIN from the aggressor side of each trade, over equal-notional buckets."""

from __future__ import annotations

import math
from collections import deque
from typing import Any

from nautilus_trader.indicators.base import Indicator
from nautilus_trader.model.enums import AggressorSide

#: E|Z| for a standard normal: the null imbalance per unit of its deviation.
HALF_NORMAL = math.sqrt(2.0 / math.pi)


class Vpin(Indicator):
    """Mean |buy - sell| / (buy + sell) over the last `window` completed buckets.

    A bucket closes at `bucket_value` of notional and a trade crossing it is split
    the way `ValueBarAggregator` splits it, so at the same step the buckets are its
    bars. A trade with no aggressor fills notional and signs nothing. `floor` is
    the VPIN random aggressor signs would read on the same sizes.
    """

    def __init__(self, bucket_value: float, window: int = 50) -> None:
        if bucket_value <= 0.0:
            raise ValueError(f"bucket_value must be positive, got {bucket_value}")
        if window < 1 or window > 16_384:
            raise ValueError(f"window must be in [1, 16384], got {window}")
        super().__init__([bucket_value, window])
        self.bucket_value = bucket_value
        self.window = window
        self._absolute: deque[float] = deque(maxlen=window)
        self._signed: deque[float] = deque(maxlen=window)
        self._floors: deque[float] = deque(maxlen=window)
        self._clear_bucket()
        #: Buckets closed, and the ones holding a signed trade, which VPIN averages.
        self.closed = 0
        self.buckets = 0
        self.unsigned = 0
        self.value = math.nan
        self.signed = math.nan
        self.floor = math.nan

    def _clear_bucket(self) -> None:
        self._buy = self._sell = self._filled = self._squares = 0.0

    def handle_trade_tick(self, tick: Any) -> None:
        if tick.aggressor_side == AggressorSide.BUYER:
            sign = 1
        elif tick.aggressor_side == AggressorSide.SELLER:
            sign = -1
        else:
            self.unsigned += 1
            sign = 0
        self.update_raw(float(tick.price), float(tick.size), sign)

    def update_raw(self, price: float, size: float, sign: int) -> None:
        """One trade of `size` at `price`, bought (+1), sold (-1) or unsigned (0)."""
        if price <= 0.0 or size <= 0.0 or sign not in (1, 0, -1):
            return
        self._set_has_inputs(True)
        while size > 0.0:
            notional = price * size
            room = self.bucket_value - self._filled
            if notional < room:
                self._add(size, sign, notional)
                return
            part = size * room / notional
            self._add(part, sign, room)
            self._close_bucket()
            size -= part

    def _add(self, size: float, sign: int, notional: float) -> None:
        self._filled += notional
        if sign == 0:
            return
        if sign > 0:
            self._buy += size
        else:
            self._sell += size
        self._squares += size * size

    def _close_bucket(self) -> None:
        self.closed += 1
        total = self._buy + self._sell
        if total > 0.0:
            imbalance = (self._buy - self._sell) / total
            self._absolute.append(abs(imbalance))
            self._signed.append(imbalance)
            self._floors.append(HALF_NORMAL * math.sqrt(self._squares) / total)
            self.buckets += 1
        self._clear_bucket()
        if len(self._absolute) == self.window:
            self.value = sum(self._absolute) / self.window
            self.signed = sum(self._signed) / self.window
            self.floor = sum(self._floors) / self.window
            self._set_initialized(True)

    def _reset(self) -> None:
        self._absolute.clear()
        self._signed.clear()
        self._floors.clear()
        self._clear_bucket()
        self.closed = self.buckets = self.unsigned = 0
        self.value = self.signed = self.floor = math.nan
