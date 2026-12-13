"""Nautilus's `LinearRegression`, fed the bar's high or its low instead of its close.

Each overrides `handle_bar` and nothing else, so the arithmetic is the
framework's; `slope` is price per bar. Pinned against the close-fed original in
`tests/test_indicator_scales.py`.
"""

from __future__ import annotations

from nautilus_trader.indicators.trend import LinearRegression
from nautilus_trader.model.data import Bar


class HighRegression(LinearRegression):
    def handle_bar(self, bar: Bar) -> None:
        self.update_raw(bar.high.as_double())


class LowRegression(LinearRegression):
    def handle_bar(self, bar: Bar) -> None:
        self.update_raw(bar.low.as_double())
