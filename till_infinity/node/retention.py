"""Closed orders and positions out of the cache and Redis, which reloads them all at start:
37,530 orders on 2026-12-26. A never-filled order goes an hour after it closed, a filled
one a day after its position closed, and the closed position once its orders are gone -
kept alone it fails the start's integrity check. `positions_closed` counts about a day."""

from __future__ import annotations

from datetime import timedelta

from nautilus_trader.common.actor import Actor
from nautilus_trader.common.config import ActorConfig

TIMER = "cache-retention"


class RetentionConfig(ActorConfig, frozen=True):
    every_minutes: int = 15
    unfilled_after_hours: float = 1.0
    filled_after_hours: float = 24.0
    #: Delete from Redis too, or a restart loads them all back.
    from_database: bool = True


def stale(cache, now_ns: int, unfilled_ns: int, filled_ns: int) -> list:
    """Closed orders past their wait that no open position holds."""
    out = []
    for order in cache.orders_closed():
        filled = order.filled_qty.as_double() > 0
        if order.ts_last + (filled_ns if filled else unfilled_ns) > now_ns:
            continue
        if filled:
            position_id = cache.position_id(order.client_order_id)
            position = cache.position(position_id) if position_id is not None else None
            if position is not None and position.is_open:
                continue
        out.append(order)
    return out


def emptied(cache, now_ns: int, filled_ns: int) -> list:
    """Closed positions past the filled wait with no order left in the cache."""
    return [
        p
        for p in cache.positions_closed()
        if p.ts_closed + filled_ns <= now_ns and not cache.orders_for_position(p.id)
    ]


class Retention(Actor):
    """Purges `stale` orders every `every_minutes`."""

    def __init__(self, config: RetentionConfig | None = None) -> None:
        super().__init__(config or RetentionConfig())
        self.purged = 0

    def on_start(self) -> None:
        self.clock.set_timer(
            TIMER, timedelta(minutes=self.config.every_minutes), callback=self.purge
        )

    def on_stop(self) -> None:
        if TIMER in self.clock.timer_names:
            self.clock.cancel_timer(TIMER)

    def purge(self, _event: object = None) -> int:
        cfg = self.config
        hour = 3600 * 10**9
        found = stale(
            self.cache,
            self.clock.timestamp_ns(),
            int(cfg.unfilled_after_hours * hour),
            int(cfg.filled_after_hours * hour),
        )
        for order in found:
            self.cache.purge_order(order.client_order_id, self.config.from_database)
        shut = emptied(self.cache, self.clock.timestamp_ns(), int(cfg.filled_after_hours * hour))
        for position in shut:
            self.cache.purge_position(position.id, self.config.from_database)
        self.purged += len(found)
        if found or shut:
            self.log.info(
                f"purged {len(found)} closed order(s) and {len(shut)} emptied position(s); "
                f"{self.purged} orders since start"
            )
        return len(found)
