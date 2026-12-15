"""The desk that carries out book-level closes, which no rule owns.

`risk.basket.BasketExit` and `risk.holdings.BookWatch` are actors and can only ask:
they publish `basket.close` on `topics.COMMANDS`. This is what acts on it. It also
closes positions whose desk is no longer running - a rule taken off the book leaves
its contracts open with nothing trailing them - and closes everything when the
operator creates the `close-all` flag file.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.identifiers import PositionId
from nautilus_trader.trading.strategy import Strategy

from ..utils import topics


class SweeperConfig(StrategyConfig, frozen=True):
    #: The strategy ids running on this node; an open position owned by none is stale.
    owners: tuple[str, ...] = ()
    #: Close positions whose desk is not running. `EXTERNAL` (opened by hand) is never stale.
    orphans: bool = True
    every_seconds: int = 60
    #: Created by the operator to close every open position; removed once acted on.
    flag: str = ".data/close-all"


class Sweeper(Strategy):
    """Closes under its own id: an owner taken off the book cannot close its own position."""

    def __init__(self, config: SweeperConfig) -> None:
        super().__init__(config)
        self.swept = 0

    def on_start(self) -> None:
        self.msgbus.subscribe(topic=topics.COMMANDS, handler=self.on_command)
        self.clock.set_timer(
            name="sweep", interval=timedelta(seconds=self.config.every_seconds), callback=self.sweep
        )

    def on_command(self, msg: object) -> None:
        if not isinstance(msg, dict) or msg.get("shape") != "basket.close":
            return
        position = self.cache.position(PositionId(str(msg.get("position_id"))))
        if position is not None and position.is_open:
            self._close(position, why=f"asked by {msg.get('gate') or 'the basket'}")

    def sweep(self, event: object = None) -> None:  # noqa: ARG002
        flag = Path(self.config.flag)
        if flag.exists():
            flag.unlink(missing_ok=True)
            for position in self.cache.positions_open():
                self._close(position, why="the operator's close-all")
            return
        if not self.config.orphans:
            return
        running = {*self.config.owners, str(self.id)}
        for position in self.cache.positions_open():
            owner = str(position.strategy_id)
            if owner not in running and owner != "EXTERNAL":
                self._close(position, why=f"stale: {owner} is not running")

    def _close(self, position, *, why: str) -> None:
        # The resting stop goes with the position: Deriv ends the contract, MT5 the ticket.
        self.close_position(position)
        self.swept += 1
        self.log.warning(f"closing {position.id} ({position.instrument_id}): {why}")
