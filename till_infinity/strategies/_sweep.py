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
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import PositionId
from nautilus_trader.trading.strategy import Strategy

from ..risk.overlap import cool
from ..risk.universe import roster
from ..utils import topics
from ..utils.dust import is_dust
from ._spot import exit_quantity


class SweeperConfig(StrategyConfig, frozen=True):
    #: The strategy ids running on this node at build; those the universe controller adds
    #: later are read from `risk.universe.roster`. An open position owned by none is stale.
    owners: tuple[str, ...] = ()
    #: Close positions whose desk is not running. `EXTERNAL` (opened by hand) is never stale.
    orphans: bool = True
    every_seconds: int = 60
    #: Created by the operator to close every open position; removed once acted on.
    flag: str = ".data/close-all"
    #: After a basket close, the same instrument and side is not re-entered for this long.
    cooldown_minutes: float = 10.0


#: Closes sent a second. Nautilus's risk engine denies past `MAX_ORDER_SUBMIT_RATE`
#: (10 a second on tis), which refused 3 of a 13-position basket close.
PER_SECOND = 5


class Pacer:
    """Closes waiting to be sent, oldest first; a denied one goes back in the queue."""

    def __init__(self) -> None:
        self.waiting: dict[object, str] = {}
        self.sent: dict[object, tuple[object, str]] = {}

    def add(self, position_id, why: str) -> None:
        if position_id not in self.waiting and all(p != position_id for p, _ in self.sent.values()):
            self.waiting.setdefault(position_id, why)

    def take(self, n: int) -> list[tuple[object, str]]:
        batch = list(self.waiting.items())[:n]
        for position_id, _ in batch:
            del self.waiting[position_id]
        return batch

    def denied(self, order_id) -> bool:
        """Requeue the close `order_id` was; True if it was one of these."""
        found = self.sent.pop(order_id, None)
        if found is None:
            return False
        self.waiting.setdefault(found[0], found[1])
        return True


class Sweeper(Strategy):
    """Closes under its own id: an owner taken off the book cannot close its own position."""

    def __init__(self, config: SweeperConfig) -> None:
        super().__init__(config)
        self.swept = 0
        self.dust: set = set()
        self.pacer = Pacer()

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
            if self.config.cooldown_minutes > 0:
                now = self.clock.timestamp_ns()
                until = now + int(self.config.cooldown_minutes * 60e9)
                side = 1 if position.is_long else -1
                cool(self.cache, [(position.instrument_id, side)], until, now)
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
        running = {*self.config.owners, *roster.running(self.cache), str(self.id)}
        for position in self.cache.positions_open():
            owner = str(position.strategy_id)
            if owner not in running and owner != "EXTERNAL":
                if not is_dust(self.cache, position):
                    self._close(position, why=f"stale: {owner} is not running")
                elif position.id not in self.dust:
                    self.dust.add(position.id)
                    self.log.info(f"{position.id} is dust, below what the venue will sell: left")

    def on_order_denied(self, event) -> None:
        if self.pacer.denied(event.client_order_id):
            self.log.warning(f"close {event.client_order_id} denied ({event.reason}); retrying")
            self._later()

    def _close(self, position, *, why: str) -> None:
        self.pacer.add(position.id, why)
        self._drain()

    def _drain(self, event: object = None) -> None:  # noqa: ARG002
        for position_id, why in self.pacer.take(PER_SECOND):
            position = self.cache.position(position_id)
            if position is None or not position.is_open:
                continue
            qty = exit_quantity(self, position)
            if qty is None:
                self.log.warning(f"cannot close {position.id}: nothing sellable")
                continue
            # The resting stop goes with the position: Deriv ends the contract, MT5 the ticket.
            order = self.order_factory.market(
                instrument_id=position.instrument_id,
                order_side=OrderSide.SELL if position.is_long else OrderSide.BUY,
                quantity=qty,
                reduce_only=True,
            )
            self.pacer.sent[order.client_order_id] = (position_id, why)
            self.submit_order(order, position_id=position.id)
            self.swept += 1
            self.log.warning(f"closing {position.id} ({position.instrument_id}): {why}")
        if self.pacer.waiting:
            self._later()

    def _later(self) -> None:
        if "sweep-drain" in self.clock.timer_names:
            return
        self.clock.set_time_alert(
            name="sweep-drain",
            alert_time=self.clock.utc_now() + timedelta(seconds=1),
            callback=self._drain,
        )
