"""Fills and closes, said out loud.

**The configuration for this existed and nothing read it.** `Settings` has carried
`notify`, `notify_fills`, `notify_closes` and `notify_declines` with the note that
"a fill is rare and always worth seeing", parsed from `TRADING_NOTIFY_FILLS` and
its siblings - and no component consumed any of them. `alerts` has one publisher,
the heartbeat, so on 2026-12-14 a desk that filled 28 orders sent one notification
in five hours and the tally read `1 sent, 0 dropped`: nothing was being filtered,
nothing was arriving.
"""

from __future__ import annotations

from typing import Any

from nautilus_trader.common.actor import Actor
from nautilus_trader.common.config import ActorConfig

from till_infinity.utils.topics import ALERTS, alert, publish

#: The engine's own node-wide event topics, as `node/persistence` subscribes them.
ORDERS = "events.order.*"
POSITIONS = "events.position.*"

#: Every alert from here carries this shape, which is the axis `NOTIFY_SHAPES`
#: narrows on. Production already names `trade` in that list.
SHAPE = "trade"


class TradeAlertsConfig(ActorConfig, frozen=True):
    """Which of the three messages to send."""

    fills: bool = True
    closes: bool = True
    #: Strategy-id prefixes whose fills are not announced: a market maker fills many times
    #: an hour and spent the alert budget a `room` or NFI close needed. Its closes still are.
    quiet_fills: tuple[str, ...] = ()


def makers() -> tuple[str, ...]:
    """Every market maker's strategy class name, from the `mm` package, so a new one is quiet."""
    from till_infinity.strategies import mm
    from till_infinity.strategies._leaves import LEAVES

    inside = f"{mm.__name__}."
    return tuple(
        leaf.strategy.__name__ for leaf in LEAVES if leaf.strategy.__module__.startswith(inside)
    )


def topics_for(config: TradeAlertsConfig) -> tuple[str, ...]:
    """The topics the flags ask for. **A function, because `msgbus` is `None`
    until the kernel registers the actor and is not writable from a test**, so the
    only way to hold the gating to its job is to decide it somewhere callable."""
    wanted = []
    if config.fills:
        wanted.append(ORDERS)
    if config.closes:
        wanted.append(POSITIONS)
    return tuple(wanted)


class TradeAlerts(Actor):
    """Turns the engine's fills and closes into alerts on `ALERTS`."""

    def __init__(self, config: TradeAlertsConfig) -> None:
        super().__init__(config)
        self._cfg = config
        self._sent = 0
        self._quiet = 0

    def on_start(self) -> None:
        for topic in topics_for(self._cfg):
            handler = self._on_order if topic == ORDERS else self._on_position
            self.msgbus.subscribe(topic=topic, handler=handler)
        self.log.info(
            f"announcing trades: fills={self._cfg.fills} closes={self._cfg.closes}, "
            f"fills quiet for {', '.join(self._cfg.quiet_fills) or 'none'}"
        )

    def on_stop(self) -> None:
        # Left subscribed, as `Announcer` is: the subscription is the bus's own,
        # and the guards below do not depend on a stop hook having run.
        self.log.info(f"announcing trades: {self._sent} published, {self._quiet} fills quiet")

    # ------------------------------------------------------------- the handlers

    def _on_order(self, event: Any) -> None:
        """**Never raises.** A Nautilus handler logs and then re-raises, and these
        are on the engine's own order topic - one throw here stops the desk over a
        message about a trade that already happened."""
        try:
            if type(event).__name__ != "OrderFilled":
                return
            owner = str(getattr(event, "strategy_id", ""))
            if any(owner.startswith(f"{p}-") for p in self._cfg.quiet_fills):
                self._quiet += 1
                return
            side = getattr(getattr(event, "order_side", None), "name", "")
            self._say(
                title=f"filled {side.lower()} {event.last_qty} {event.instrument_id}",
                body=f"at {event.last_px}",
                instrument=str(event.instrument_id),
                # `ref` keys the repeat filter, so two fills on one instrument
                # inside the cooldown are two alerts rather than one and a drop.
                ref=str(getattr(event, "client_order_id", "")),
                event="fill",
            )
        except Exception as exc:
            self.log.warning(f"announcing trades: could not report a fill: {exc}")

    def _on_position(self, event: Any) -> None:
        """As `_on_order`, and for the same reason."""
        try:
            if type(event).__name__ != "PositionClosed":
                return
            pnl = getattr(event, "realized_pnl", None)
            self._say(
                title=f"closed {event.instrument_id} for {pnl}",
                body=f"opened at {getattr(event, 'avg_px_open', '')}, closed at "
                f"{getattr(event, 'avg_px_close', '')}",
                instrument=str(event.instrument_id),
                ref=str(getattr(event, "position_id", "")),
                event="close",
                # A losing close is worth more attention than a winning one, and
                # `NOTIFY_MIN_INTERVAL` is the floor a reader sets on that.
                level="warning" if _negative(pnl) else "info",
            )
        except Exception as exc:
            self.log.warning(f"announcing trades: could not report a close: {exc}")

    def _say(self, **built: Any) -> None:
        """One alert, with `shape` inside `fields` where the filter reads it."""
        publish(self, ALERTS, alert(shape=SHAPE, source="trading", **built))
        self._sent += 1


def _negative(pnl: Any) -> bool:
    """True for a loss, for anything that can be read as a number."""
    try:
        return float(getattr(pnl, "as_double", lambda: pnl)()) < 0
    except Exception:
        try:
            return float(str(pnl).split()[0]) < 0
        except Exception:
            return False
