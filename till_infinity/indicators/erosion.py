"""Top-of-book depth against its own recent mean: is the book thinning?

Unmeasured against outcomes; method, hypothesis and kill criteria are in
`quant-research/research/docs/liquidity-erosion.md`.
"""

from __future__ import annotations

import math
from typing import Any

from nautilus_trader.indicators.base import Indicator

NANOS = 1_000_000_000


class LiquidityErosion(Indicator):
    """`value` is depth over its time-clock EWMA, ~1.0 at steady state, unitless.

    Depth is `bid_size + ask_size`, divided by seconds to `close_time_ns` when
    one is given; `None` reads plain depth, for instruments that do not expire.
    `value` is pinned to 1.0 for the first `warmup_samples` quotes.
    """

    def __init__(
        self,
        *,
        close_time_ns: int | None = None,
        ewma_half_life_s: float = 60.0,
        warmup_samples: int = 5,
        low_threshold: float = 0.5,
        high_threshold: float = 1.5,
        epsilon: float = 1e-9,
    ) -> None:
        if ewma_half_life_s <= 0:
            raise ValueError(f"ewma_half_life_s must be > 0, got {ewma_half_life_s}")
        if warmup_samples < 1:
            raise ValueError(f"warmup_samples must be >= 1, got {warmup_samples}")
        if low_threshold >= high_threshold:
            raise ValueError(f"low_threshold {low_threshold} must be < high {high_threshold}")
        super().__init__(
            [close_time_ns, ewma_half_life_s, warmup_samples, low_threshold, high_threshold]
        )
        self.close_time_ns = None if close_time_ns is None else int(close_time_ns)
        self.half_life_s = float(ewma_half_life_s)
        self.warmup_samples = int(warmup_samples)
        self.low_threshold = float(low_threshold)
        self.high_threshold = float(high_threshold)
        self.epsilon = float(epsilon)
        self._reset()

    def handle_quote_tick(self, tick: Any) -> None:
        self.update_raw(
            bid_size=float(tick.bid_size),
            ask_size=float(tick.ask_size),
            ts_ns=int(tick.ts_event),
        )

    def update_raw(self, *, bid_size: float, ask_size: float, ts_ns: int) -> float:
        """Advance by one quote and return `value`."""
        depth = max(0.0, bid_size) + max(0.0, ask_size)
        # Both sizes zero is an unreported size, not an empty book: MT5 often
        # sends 0/0, and reading it as depth 0 would make every such feed erode.
        # `unreported` counts them so a feed with no sizes is visible.
        if depth == 0.0:
            self.unreported += 1
            return self.value
        if self.close_time_ns is None:
            raw = depth
        else:
            raw = depth / max(1.0, (self.close_time_ns - ts_ns) / NANOS)

        if self.samples == 0:
            self.ewma = raw
        else:
            dt_s = max(0.0, (ts_ns - self._last_ts_ns) / NANOS)
            decay = math.pow(0.5, dt_s / self.half_life_s)
            self.ewma = decay * self.ewma + (1.0 - decay) * raw
        self.raw = raw
        self._last_ts_ns = ts_ns
        self.samples += 1

        self._set_has_inputs(True)
        if self.samples >= self.warmup_samples:
            self._set_initialized(True)
            self.value = raw / max(self.ewma, self.epsilon)
        return self.value

    def is_eroding(self) -> bool:
        return self.initialized and self.value < self.low_threshold

    def is_thickening(self) -> bool:
        return self.initialized and self.value > self.high_threshold

    def _reset(self) -> None:
        self.ewma = 0.0
        self.raw = 0.0
        self._last_ts_ns = 0
        self.samples = 0
        self.unreported = 0
        self.value = 1.0
