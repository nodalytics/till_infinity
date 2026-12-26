"""The ETF poll as an actor: fetch on a timer, keep the history, publish the summary.

Reads and publishes only. The fetch runs on the executor and its result is published
from a timer, so the bus is only touched on the loop's thread. Each poll re-reads the
whole `/flows` history, so days missed while the node was down are filled on the next.
"""

from __future__ import annotations

import time
from datetime import timedelta
from pathlib import Path
from typing import Any

from nautilus_trader.common.actor import Actor
from nautilus_trader.config import ActorConfig

from ...utils import topics
from . import llama
from .history import History, load, save

#: Seconds between looks for a finished poll.
POLL_S = 5


class EtfConfig(ActorConfig, frozen=True):
    #: Flows are daily and land after the US close; hourly catches a day within the hour.
    every_minutes: float = 60.0
    base_url: str = llama.BASE
    history: str = ".data/live/etf-history.json"
    snapshot: str = ".data/live/etf.json"


class EtfFlows(Actor):
    def __init__(self, config: EtfConfig) -> None:
        super().__init__(config)
        self._cfg = config
        self.history_path = Path(config.history)
        self.snapshot_path = Path(config.snapshot)
        self.history = History()
        self.last: dict[str, Any] = {}
        self._done: tuple[Any, Any, float] | None = None
        self._error = ""
        self._busy = False

    def on_start(self) -> None:
        self.history = load(self.history_path)
        every = timedelta(minutes=self._cfg.every_minutes)
        self.clock.set_timer(name="etf-fetch", interval=every, callback=self._kick)
        self.clock.set_timer(
            name="etf-poll", interval=timedelta(seconds=POLL_S), callback=self._collect
        )
        self._kick()

    def _kick(self, event: object = None) -> None:  # noqa: ARG002
        if self._busy:
            return
        self._busy = True
        self.queue_for_executor(self._fetch)

    def _fetch(self) -> None:
        try:
            flows, overview = llama.fetch(self._cfg.base_url)
            self._done = (flows, overview, time.time())
        except Exception as exc:  # a failed poll keeps the last history
            self._error = f"{type(exc).__name__}: {exc}"
        finally:
            self._busy = False

    def _collect(self, event: object = None) -> None:  # noqa: ARG002
        if self._error:
            self.log.warning(f"etf flows poll failed: {self._error}")
            self._error = ""
        done, self._done = self._done, None
        if done is not None:
            self.ingest(*done)

    def ingest(self, flows: Any, overview: Any, now: float) -> dict[str, Any]:
        """Merge one poll's bodies into the history, then publish and write the summary."""
        added, revised = self.history.merge_totals(llama.parse_flows(flows), now)
        self.history.merge_funds(llama.parse_overview(overview), now)
        out = self.history.summary(now) | {"added": added, "revised": revised}
        self.last = out
        topics.publish(self, topics.ETF, out)
        for path, body in ((self.history_path, self.history.dump()), (self.snapshot_path, out)):
            try:
                save(path, body)
            except OSError as exc:
                self.log.warning(f"cannot write {path}: {exc}")
        self.log.info(f"etf flows: {added} days added, {revised} revised; {_line(out)}")
        return out


def _line(out: dict[str, Any]) -> str:
    parts = []
    for asset, a in out["assets"].items():
        if a["last"]:
            day = a["last"][-1]
            parts.append(f"{asset} {day['day']} {day['usd'] / 1e6:+.1f}M")
    return ", ".join(parts) or "no days"
