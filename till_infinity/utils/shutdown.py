"""Whether the node itself is stopping, as against one desk being stopped or removed.

`Trader.stop` stops every actor before any strategy, so `Shutdown.on_stop` has marked
the cache by the time a strategy's `on_stop` reads `stopping`. A strategy stopped
alone - removed by the universe controller, or stopped by the operator - reads False.
"""

from __future__ import annotations

from nautilus_trader.common.actor import Actor
from nautilus_trader.config import ActorConfig

KEY = "node.stopping"


def stopping(cache) -> bool:
    return cache.get(KEY) == b"1"


class Shutdown(Actor):
    """Marks the cache while the node stops; cleared on start, since Redis may persist it."""

    def __init__(self, config: ActorConfig | None = None) -> None:
        super().__init__(config or ActorConfig(component_id="Shutdown"))

    def on_start(self) -> None:
        self.cache.add(KEY, b"0")

    def on_stop(self) -> None:
        self.cache.add(KEY, b"1")
