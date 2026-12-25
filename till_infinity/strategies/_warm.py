"""Warming a rule's registered indicators from history, so a restart does not wait.

Nautilus feeds a `request_bars` response to the indicators registered for that bar type
and never to `on_bar` (`Actor.handle_bar(bar, historical=True)`), so history fills the
rule's state without trading on any of it.
"""

from __future__ import annotations

from typing import Any


def warm(strategy: Any, bar_type: Any, bars: int, done: Any = None) -> None:
    """Ask for the last `bars` bars of `bar_type`; nothing when `bars` is 0.

    A composite bar type cannot be requested - Nautilus refuses `request_bars` for one
    and wants `request_aggregated_bars`.
    """
    if bars <= 0:
        return
    start = strategy.clock.utc_now() - bar_type.spec.timedelta * bars
    if bar_type.is_composite():
        strategy.request_aggregated_bars(
            [bar_type], start, limit=bars, callback=done, include_external_data=False
        )
        return
    _page(strategy, bar_type, start, bars, done)


#: Bars a venue returns per history request. Bybit stops at 1,000 counted from `start`,
#: so one request for 2,500 returned the oldest 1,000 and left a five-day gap to now.
PAGE = 1_000


def _page(strategy: Any, bar_type: Any, start: Any, left: int, done: Any) -> None:
    """Request `left` bars from `start` a page at a time, each after the last has been read,
    so the indicators see them oldest first."""
    if left <= PAGE:
        strategy.request_bars(bar_type, start, limit=left, callback=done)
        return
    end = start + bar_type.spec.timedelta * PAGE

    def more(request: object) -> None:  # noqa: ARG001
        _page(strategy, bar_type, end, left - PAGE, done)

    strategy.request_bars(bar_type, start, end=end, limit=PAGE, callback=more)
