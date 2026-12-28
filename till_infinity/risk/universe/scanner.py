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
from ...utils.pairs import HOME, product
from . import rates
from .markets import market
from .membership import Membership
from .owned import coin as coin_of
from .owned import owned
from .screen import Filters, rank
from .sweep import Sweep, report, run

#: Seconds between looks for a finished sweep.
POLL_S = 5


class ScanConfig(ActorConfig, frozen=True):
    venue: str
    #: The venue's exchange: `bybit` or `binance`.
    kind: str
    #: Empty is the exchange's own public host.
    #: The scan set, "" for the main one; the market makers' ("mm") also drops `held`
    #: and the main set's active coins, so one coin is one bet.
    set: str = ""
    base_url: str = ""
    every_minutes: float = 60.0
    top_n: int = 10
    exit_rank: int = 0
    misses: int = 3
    #: Least time seated before misses can evict a coin; the main set's NFI desks hold 8 days.
    dwell_hours: float = 192.0
    #: The quotes a pair may have; every amount below is in USD whatever the quote.
    quotes: tuple[str, ...] = (HOME,)
    min_turnover: float = 300_000.0
    max_turnover: float = 15_000_000.0
    min_median: float = 300_000.0
    max_median: float = 0.0
    days: int = 30
    max_spread_bps: float = 30.0
    min_spread_bps: float = 0.0
    max_tick_bps: float = 0.0
    min_top_quote: float = 0.0
    min_spread_vol: float = 0.0
    #: Bybit's `spot` or `linear`; the venue's other kinds scan spot only.
    product: str = "spot"
    skip_flagged: bool = True
    exclude: tuple[str, ...] = ()
    #: Instruments, as a desk names them, that other desks trade on this venue.
    held: tuple[str, ...] = ()
    #: The market makers' strategy classes; every other desk's position or order is a bet
    #: that keeps this set off its coin, read again at each scan.
    makers: tuple[str, ...] = ()
    #: Whether a seat in this set is a desk on the coin, which the market makers keep off.
    #: False where the screener spawns desks only on an entry, and then holding is checked.
    claims: bool = True
    #: Where the last scan is written, for the API and to restore seats after a restart.
    snapshot: str = ".data/live/universe-{venue}.json"


def _bet(instrument: str) -> tuple[str, str]:
    """The coin and the product: the main set's `ETHUSDT-SPOT` takes `ETHBTC-SPOT` too."""
    return coin_of(instrument), product(instrument)[1]


class UniverseScanner(Actor):
    def __init__(self, config: ScanConfig) -> None:
        super().__init__(config)
        self._cfg = config
        self.market = market(config.kind, config.base_url, config.product)
        self.filters = Filters(
            quotes=tuple(config.quotes),
            min_turnover=config.min_turnover,
            max_turnover=config.max_turnover,
            min_median=config.min_median,
            max_median=config.max_median,
            days=config.days,
            max_spread_bps=config.max_spread_bps,
            min_spread_bps=config.min_spread_bps,
            max_tick_bps=config.max_tick_bps,
            min_top_quote=config.min_top_quote,
            min_spread_vol=config.min_spread_vol,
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
        #: The main set's active instruments on this venue, kept off the market makers'.
        self.taken: set[str] = set()
        #: Coin -> why, for each coin the last scan left out because another book owns it.
        self.excluded: dict[str, str] = {}

    def on_start(self) -> None:
        self._restore()
        if self._cfg.set:
            topics.subscribe(self, topics.UNIVERSE, self._main)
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

    def _main(self, msg: object) -> None:
        if isinstance(msg, dict) and msg.get("venue") == self._cfg.venue and not msg.get("set"):
            claims = msg.get("claims", True)
            self.taken = {str(s) for s in msg.get("instruments") or []} if claims else set()

    def publish_scan(self, done: Sweep) -> dict[str, Any]:
        """Step the seats on `done`, mark each coin, publish and write the result."""
        evicted: list[str] = []
        if self._cfg.set:
            evicted = self._bar(done)
        joined, left = self.members.step(done.ranks(), done.listed(), done.at)
        left = evicted + left
        ranks = done.ranks()
        active = sorted(self.members.seats, key=lambda s: (ranks.get(s) or 10**9, s))
        for coin in done.coins:
            coin.active = coin.symbol in self.members.seats
        out = report(done) | {
            "venue": self._cfg.venue,
            "set": self._cfg.set,
            "claims": self._cfg.claims,
            "top_n": self.members.top_n,
            "exit_rank": self.members.outside,
            "active": active,
            "instruments": [self.market.instrument(s) for s in active],
            "joined": joined,
            "left": left,
            "seats": self.members.dump(),
            "excluded": dict(self.excluded),
            "filters": asdict(self.filters) | {"exclude": sorted(self.filters.exclude)},
        }
        self.last = out
        rates.write(self.cache, self._cfg.venue, done.rates, done.at)
        topics.publish(self, topics.UNIVERSE, out)
        self._write(out)
        self.log.info(
            f"universe {self._cfg.venue}{self._cfg.set and '/' + self._cfg.set}: "
            f"{out['listed']} listed, {out['passed']} passed, "
            f"active {', '.join(active) or 'none'}; joined {joined or '-'}, left {left or '-'} "
            f"({done.requests} requests, {done.took_s}s)"
        )
        return out

    def _bar(self, done: Sweep) -> list[str]:
        """Mark the main set's coins and other books' coins off this set; an owned coin also
        loses its seat now, not after its misses and dwell. Returns the seats it took."""
        books = owned(self.cache, self._cfg.venue, self._cfg.held, self._cfg.makers)
        taken = {_bet(name) for name in self.taken}
        self.excluded = {}
        # A pair ranked out as `same_base` is read too: its sibling taken, it must not rerank in.
        for c in (c for c in done.coins if c.why in ("", "same_base")):
            if _bet(self.market.instrument(c.symbol)) in taken:
                c.why, c.rank = "taken", 0
            elif coin_of(c.symbol) in books:
                c.why, c.rank = "owned", 0
                self.excluded[c.symbol] = books[coin_of(c.symbol)]
        done.ranked = rank(done.coins)
        evicted = self.members.evict(s for s in list(self.members.seats) if coin_of(s) in books)
        self.excluded |= {s: books[coin_of(s)] for s in evicted}
        if self.excluded:
            said = ", ".join(f"{s} ({why})" for s, why in sorted(self.excluded.items()))
            self.log.info(f"universe {self._cfg.venue}/{self._cfg.set}: another book owns {said}")
        return evicted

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
