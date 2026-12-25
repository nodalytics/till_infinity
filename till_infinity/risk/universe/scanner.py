"""The universe scan as an actor: sweep a venue's spot book on a timer, publish the active set.

Reads and publishes only. The sweep runs on the executor, off the event loop, and
its result is picked up and published from a timer, so the bus is only touched on
the loop's thread. The node's controller is what adds and retires desks.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from typing import Any

from nautilus_trader.common.actor import Actor
from nautilus_trader.config import ActorConfig

from ...utils import topics
from .markets import market
from .membership import Membership
from .screen import Filters
from .sweep import Sweep, report, run

#: Seconds between looks for a finished sweep.
POLL_S = 5


class ScanConfig(ActorConfig, frozen=True):
    venue: str
    #: The venue's exchange: `bybit` or `binance`.
    kind: str
    #: Empty is the exchange's own public host.
    base_url: str = ""
    every_minutes: float = 60.0
    top_n: int = 10
    exit_rank: int = 0
    misses: int = 3
    dwell_hours: float = 24.0
    quote: str = "USDT"
    min_turnover: float = 300_000.0
    max_turnover: float = 15_000_000.0
    min_median: float = 300_000.0
    max_median: float = 0.0
    days: int = 30
    max_spread_bps: float = 30.0
    skip_flagged: bool = True
    exclude: tuple[str, ...] = ()
    #: Where the last scan is written, for the API and to restore seats after a restart.
    snapshot: str = ".data/live/universe-{venue}.json"


class UniverseScanner(Actor):
    def __init__(self, config: ScanConfig) -> None:
        super().__init__(config)
        self._cfg = config
        self.market = market(config.kind, config.base_url)
        self.filters = Filters(
            quote=config.quote,
            min_turnover=config.min_turnover,
            max_turnover=config.max_turnover,
            min_median=config.min_median,
            max_median=config.max_median,
            days=config.days,
            max_spread_bps=config.max_spread_bps,
            skip_flagged=config.skip_flagged,
            exclude=frozenset(config.exclude),
        )
        self.members = Membership(
            top_n=config.top_n,
            exit_rank=config.exit_rank,
            misses=config.misses,
            dwell_s=config.dwell_hours * 3600.0,
        )
        self.path = Path(config.snapshot.format(venue=config.venue.lower()))
        self.last: dict[str, Any] = {}
        self._done: Sweep | None = None
        self._error = ""
        self._busy = False

    def on_start(self) -> None:
        self._restore()
        every = timedelta(minutes=self._cfg.every_minutes)
        self.clock.set_timer(name="universe-scan", interval=every, callback=self._kick)
        self.clock.set_timer(
            name="universe-poll", interval=timedelta(seconds=POLL_S), callback=self._collect
        )
        self._kick()

    def _kick(self, event: object = None) -> None:  # noqa: ARG002
        if self._busy:
            return
        self._busy = True
        self.queue_for_executor(self._sweep)

    def _sweep(self) -> None:
        try:
            self._done = run(self.market, self.filters)
        except Exception as exc:  # a failed sweep keeps the last active set
            self._error = f"{type(exc).__name__}: {exc}"
        finally:
            self._busy = False

    def _collect(self, event: object = None) -> None:  # noqa: ARG002
        if self._error:
            self.log.warning(f"universe scan on {self._cfg.venue} failed: {self._error}")
            self._error = ""
        done, self._done = self._done, None
        if done is not None:
            self.publish_scan(done)

    def publish_scan(self, done: Sweep) -> dict[str, Any]:
        """Step the seats on `done`, mark each coin, publish and write the result."""
        joined, left = self.members.step(done.ranks(), done.listed(), done.at)
        ranks = done.ranks()
        active = sorted(self.members.seats, key=lambda s: (ranks.get(s) or 10**9, s))
        for coin in done.coins:
            coin.active = coin.symbol in self.members.seats
        out = report(done) | {
            "venue": self._cfg.venue,
            "top_n": self.members.top_n,
            "exit_rank": self.members.outside,
            "active": active,
            "instruments": [self.market.instrument(s) for s in active],
            "joined": joined,
            "left": left,
            "seats": self.members.dump(),
            "filters": asdict(self.filters) | {"exclude": sorted(self.filters.exclude)},
        }
        self.last = out
        topics.publish(self, topics.UNIVERSE, out)
        self._write(out)
        self.log.info(
            f"universe {self._cfg.venue}: {out['listed']} listed, {out['passed']} passed, "
            f"active {', '.join(active) or 'none'}; joined {joined or '-'}, left {left or '-'} "
            f"({done.requests} requests, {done.took_s}s)"
        )
        return out

    def _write(self, out: dict[str, Any]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            spare = self.path.with_suffix(".tmp")
            spare.write_text(json.dumps(out))
            os.replace(spare, self.path)
        except OSError as exc:
            self.log.warning(f"cannot write {self.path}: {exc}")

    def _restore(self) -> None:
        try:
            saved = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return
        if saved.get("venue") == self._cfg.venue:
            self.members.load(saved.get("seats") or {})
