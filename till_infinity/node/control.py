"""The one thing inside the node that acts on what the dashboard asks.

ADR 0007: the dashboard publishes an intent and stops; this decides. It is an
`Actor` rather than part of a strategy because the question "may this rule
trade" is the book's and not any one rule's, and because an `Actor` has no
`submit_order` at all - the thing that applies a pause cannot place an order
by mistake.

**Validation happens here, on the node, and that is the point.** A dashboard
that could change which rules run without this check would be a way to apply a
bad configuration live, where preflight's job is to refuse it. On 2026-12-11
preflight rejected an image naming two retired rules and left the running desk
untouched; an intent naming one of those must be refused in the same way and
said out loud, not applied.
"""

from __future__ import annotations

from typing import Any

from nautilus_trader.common.actor import Actor
from nautilus_trader.common.config import ActorConfig
from nautilus_trader.model.data import DataType

from ..utils.control import ACTIONS, CLIENT, ControlIntent


class ControlConfig(ActorConfig, frozen=True):
    """Off unless asked, like the ladder it sits beside."""

    #: Rules this may pause and resume. **Empty means none**, so a node that
    #: has not been told what the dashboard may touch refuses everything
    #: rather than accepting anything - the same direction preflight fails in.
    rules: tuple[str, ...] = ()


class ControlActor(Actor):
    """Receive an intent, check it, apply it or refuse it by name."""

    def __init__(self, config: ControlConfig) -> None:
        super().__init__(config)
        self._allowed = frozenset(config.rules)
        #: What has been asked and what came of it, so a refusal is visible
        #: without reading the log line by line.
        self.tally: dict[str, int] = {"applied": 0, "refused": 0}
        #: Rules currently paused by an intent. The desks read it; nothing
        #: here reaches an order.
        self.paused: set[str] = set()

    def on_start(self) -> None:
        self.subscribe_data(DataType(ControlIntent), client_id=CLIENT)
        if not self._allowed:
            self.log.warning(
                "control is listening and will refuse every intent: "
                "no rules are configured as controllable"
            )
        else:
            self.log.info(f"control may pause or resume: {sorted(self._allowed)}")

    def on_data(self, data: Any) -> None:
        if not isinstance(data, ControlIntent):
            return
        why = self._refuse(data)
        if why:
            self.tally["refused"] += 1
            self.log.warning(f"refused {data.action!r} on {data.rule!r}: {why}")
            return
        if data.action == "pause":
            self.paused.add(data.rule)
        else:
            self.paused.discard(data.rule)
        self.tally["applied"] += 1
        self.log.info(f"{data.action} {data.rule} (asked by {data.actor or 'unknown'})")

    def _refuse(self, intent: ControlIntent) -> str:
        """Why this intent will not be honoured, or an empty string.

        **Named reasons, not a boolean.** A dashboard that is told "no" and not
        why is a dashboard whose operator retries, and a rule that was renamed
        reads exactly like a rule that is not permitted.
        """
        if intent.action not in ACTIONS:
            return f"unknown action, expected one of {ACTIONS}"
        if not intent.rule:
            return "no rule named"
        if intent.rule not in self._allowed:
            return f"not a controllable rule; configured: {sorted(self._allowed) or 'none'}"
        return ""

    def on_stop(self) -> None:
        self.log.info(f"control stopping, {self.tally}, paused={sorted(self.paused)}")
