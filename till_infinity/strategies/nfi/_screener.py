"""One NFI frame per coin of the main scan, and each rule's entry read off it at every 5m close.

The frame and the test are the desks' own - `_nfi.Frame`, each rule's `signals`, `_nfi.enters` -
so what fires here is what a flat desk on the coin enters on. It reads and publishes only: the
universe controller spawns that rule's desk on the coin and hands it a copy of the frame, which
decides the same bar again with the same code. One frame serves all three rules.
"""

from __future__ import annotations

import asyncio
import copy
import json
import threading
import time
from datetime import timedelta
from typing import Any

import httpx
from nautilus_trader.common.actor import Actor
from nautilus_trader.config import ActorConfig
from nautilus_trader.model.data import Bar, BarType

from ...risk.universe.markets import Fetcher, market
from ...utils import topics
from .._warm import warm
from . import _nfi, _slow, nfi_v2, nfi_v3, nfi_v6
from ._nfi import STEP, Frame

SIGNALS = {nfi_v2.RULE: nfi_v2.signals, nfi_v3.RULE: nfi_v3.signals, nfi_v6.RULE: nfi_v6.signals}
#: Seconds between looks for fires the feed thread found; they are published from the loop.
POLL_S = 1
SUMMARY_EVERY = timedelta(hours=1)


class ScreenerConfig(ActorConfig, frozen=True):
    venue: str
    rules: tuple[str, ...] = tuple(SIGNALS)
    #: The desks' bar type past the instrument, as `node.desks.bar_type` writes it.
    bar_spec: str = "5-MINUTE-LAST"
    source: str = "EXTERNAL"
    #: "rest" reads the venue's public klines on a thread of its own and keeps no Bar; "bars"
    #: subscribes through the data client, whose cache keeps every bar, and serves a backtest.
    feed: str = "rest"
    #: The venue's exchange and its public host ("" is the exchange's own), for "rest".
    kind: str = "bybit"
    base_url: str = ""
    warm_bars: int = _nfi.WARM_BARS
    #: Seconds after a close before its candle is asked for, and before a missing one is again.
    settle_s: float = 3.0
    #: Share of one core the warm-up may take; it sleeps the rest, so the desks keep the loop.
    warm_share: float = 0.5


class Screener(Actor):
    def __init__(self, config: ScreenerConfig) -> None:
        super().__init__(config)
        self.venue = config.venue
        self.rules = tuple(r for r in config.rules if r in SIGNALS)
        #: Symbol, as a desk names it, to its frame and to the exchange's own name for it.
        self.frames: dict[str, Frame] = {}
        self.raw: dict[str, str] = {}
        #: Coins whose history is not folded yet; with "bars", their live bars wait here.
        self.cold: dict[str, list[Bar]] = {}
        self.fired = dict.fromkeys(self.rules, 0)
        #: Since the last summary: candles folded, coins whose candle never came, fires, desks.
        self.folded = self.stale = self.spawned = 0
        self.hour_fires = dict.fromkeys(self.rules, 0)
        self.lock = threading.Lock()
        #: BTC's closed 4h candles on this venue, for every desk's BTC trend line.
        self.leader = _slow.Slow()
        self.leader_new: dict[str, Any] | None = None
        self.pending: list[dict[str, Any]] = []
        self.errors: list[str] = []
        self.market = market(config.kind, config.base_url) if config.feed == "rest" else None
        #: The feed thread's own loop and connection pool, kept between reads.
        self.loop: asyncio.AbstractEventLoop | None = None
        self.http: Any = None
        self._nudge = threading.Event()
        self._halt = threading.Event()
        #: Symbol to the open (s) of the last candle screened, kept across restarts.
        self.screened: dict[str, int] = {}
        self._kept: dict[str, int] = {}

    def _key(self) -> str:
        return f"nfi.screened.{self.venue}"

    def restore(self, raw: bytes | None) -> None:
        if raw:
            with self.lock:
                self.screened = {str(k): int(v) for k, v in json.loads(raw).items()}
                self._kept = dict(self.screened)

    def changed(self) -> bytes | None:
        """The screened candles to keep, when they moved since last kept."""
        with self.lock:
            if self.screened == self._kept:
                return None
            self._kept = dict(self.screened)
        return json.dumps(self._kept).encode()

    def on_start(self) -> None:
        self.restore(self.cache.get(self._key()))
        topics.subscribe(self, topics.UNIVERSE, self.on_scan)
        self.clock.set_timer(
            name="nfi-screen-summary", interval=SUMMARY_EVERY, callback=self._summary
        )
        if self.market is None:
            return
        every = timedelta(seconds=POLL_S)
        self.clock.set_timer(name="nfi-screen-publish", interval=every, callback=self._publish)
        self._halt.clear()
        name = f"nfi-screen-{self.venue}"
        threading.Thread(target=self._run, name=name, daemon=True).start()

    def on_stop(self) -> None:
        self._halt.set()
        self._nudge.set()

    def bar_type(self, symbol: str) -> BarType:
        cfg = self.config
        return BarType.from_str(f"{symbol}.{self.venue}-{cfg.bar_spec}-{cfg.source}")

    def on_scan(self, msg: object) -> None:
        if not isinstance(msg, dict) or msg.get("venue") != self.venue or msg.get("set"):
            return
        names = [str(s) for s in msg.get("instruments") or []]
        want = dict(zip(names, [str(s) for s in msg.get("active") or names], strict=False))
        for symbol in sorted(set(want) - set(self.frames)):
            self._watch(symbol, want[symbol])
        for symbol in sorted(set(self.frames) - set(want)):
            self._drop(symbol)
        self._nudge.set()

    def _watch(self, symbol: str, raw: str) -> None:
        bar_type = self.bar_type(symbol)
        if self.cache.instrument(bar_type.instrument_id) is None:
            self.log.warning(f"screener: {bar_type.instrument_id} is not loaded; not screened")
            return
        with self.lock:
            self.frames[symbol], self.raw[symbol] = Frame(), raw
            if self.config.warm_bars > 0:
                self.cold[symbol] = []
        if self.market is not None:
            return
        self.subscribe_bars(bar_type)
        if self.config.warm_bars > 0:
            warm(self, bar_type, self.config.warm_bars, lambda _: self._warmed(symbol))

    def _drop(self, symbol: str) -> None:
        with self.lock:
            self.frames.pop(symbol, None)
            self.raw.pop(symbol, None)
            self.cold.pop(symbol, None)
        if self.market is None:
            self.unsubscribe_bars(self.bar_type(symbol))

    def seed(self, symbol: str) -> Frame | None:
        """A copy of the coin's warm frame for a desk to start from; None while it is cold."""
        with self.lock:
            frame = self.frames.get(symbol)
            if frame is None or symbol in self.cold or not frame.initialized:
                return None
            return copy.deepcopy(frame)

    def note_spawned(self) -> None:
        """The controller spawned a desk off one of this screener's fires."""
        with self.lock:
            self.spawned += 1

    def summary(self) -> str:
        """What the screener did since the last summary, and the counters reset."""
        with self.lock:
            fires = " · ".join(f"{r} {n}" for r, n in self.hour_fires.items())
            line = (
                f"screener {self.venue}: {len(self.frames)} coins ({len(self.cold)} cold), "
                f"{self.folded} candles folded, {self.stale} stale, fires {fires}, "
                f"{self.spawned} desk(s) spawned"
            )
            self.folded = self.stale = self.spawned = 0
            self.hour_fires = dict.fromkeys(self.rules, 0)
        return line

    def _summary(self, event: object = None) -> None:  # noqa: ARG002
        self.log.info(self.summary())

    def screen(self, symbol: str, frame: Frame) -> list[dict[str, Any]]:
        """Each rule whose entry fires on the frame's last candle, as the controller reads it.
        After `until`, in ns, the next candle has closed and this one is stale."""
        out = []
        for rule in self.rules:
            arms, sell = SIGNALS[rule](frame)
            if _nfi.enters(arms, sell):
                hit = [k for k, on in arms.items() if on]
                until = (frame.last_open + 2 * STEP) * 1_000_000_000
                msg = {"venue": self.venue, "instrument": symbol, "rule": rule, "arms": hit}
                out.append(msg | {"open": frame.last_open, "until": until})
                self.hour_fires[rule] += 1
        return out

    def _announce(self, fires: list[dict[str, Any]]) -> None:
        for msg in fires:
            self.fired[msg["rule"]] += 1
            topics.publish(self, topics.SCREENED, msg)

    def _warmed(self, symbol: str) -> None:
        """ "bars": a live bar that closed while history was arriving is folded after it."""
        frame = self.frames.get(symbol)
        for bar in self.cold.pop(symbol, []):
            if frame is not None:
                frame.handle_bar(bar)
        if frame is not None and not frame.initialized:
            self.log.warning(f"screener: {symbol} history left the frame cold")

    def on_historical_data(self, data: Any) -> None:
        if isinstance(data, Bar) and (frame := self.frames.get(_symbol(data))) is not None:
            frame.handle_bar(data)

    def on_bar(self, bar: Bar) -> None:
        symbol = _symbol(bar)
        frame = self.frames.get(symbol)
        if frame is None or bar.bar_type != self.bar_type(symbol):
            return
        if symbol in self.cold:
            self.cold[symbol].append(bar)
            return
        frame.handle_bar(bar)
        self.folded += frame.fresh
        if frame.fresh and frame.initialized:
            self._announce(self.screen(symbol, frame))

    def _publish(self, event: object = None) -> None:  # noqa: ARG002
        """ "rest": the thread's fires and failures, on the loop, where the bus may be used."""
        with self.lock:
            fires, self.pending = self.pending, []
            errors, self.errors = self.errors, []
        if (kept := self.changed()) is not None:
            self.cache.add(self._key(), kept)
        with self.lock:
            leader, self.leader_new = self.leader_new, None
        if leader:
            _slow.write_leader(self.cache, self.venue, leader, time.time())
        for error in errors:
            self.log.warning(f"screener {self.venue}: {error}")
        self._announce(fires)

    def _run(self) -> None:
        """ "rest": each close first, read again once if a candle was missing, then one cold
        coin at a time, sleeping off its share of a core."""
        settle = self.config.settle_s
        due, again = _next_close(time.time()) + settle, True
        while not self._halt.is_set():
            now = time.time()
            try:
                if now >= due:
                    self.read_leader(now)
                    late = self.close(now, final=not again) and again
                    due = now + settle if late else _next_close(now) + settle
                    again = not late
                    continue
                cold = next(iter(self.cold), None)
                if cold is not None:
                    spent = time.process_time()
                    self.warm(cold, now)
                    spent = time.process_time() - spent
                    share = min(max(self.config.warm_share, 0.05), 1.0)
                    self._halt.wait(min(spent * (1 - share) / share, max(due - time.time(), 0)))
                    continue
            except Exception as exc:  # a failed read keeps the frames; the next pass retries
                with self.lock:
                    self.errors.append(f"{type(exc).__name__}: {exc}")
                self._halt.wait(settle)
                continue
            self._nudge.wait(min(max(due - now, 0.0), 60.0))
            self._nudge.clear()

    def warm(self, symbol: str, now: float) -> None:
        """Fold the coin's last `warm_bars` closed candles into its cold frame, and give it the
        closed 4h candles its trend readings need; without those the readings stay absent."""
        with self.lock:
            raw, frame = self.raw.get(symbol), self.frames.get(symbol)
        if raw is None or frame is None:
            return
        last = int(now) // STEP * STEP - STEP
        rows = self._candles(raw, last, STEP, self.config.warm_bars)
        for row in rows:
            frame.update_raw(*row)
        try:
            last4 = int(now) // _slow.H4 * _slow.H4 - _slow.H4
            for t, _o, high, _lo, close, _v in self._candles(raw, last4, _slow.H4, _slow.KEEP):
                frame.slow.add(t, high, close)
        except Exception as exc:  # the readings are absent; the frame still trades
            with self.lock:
                self.errors.append(f"{symbol}: no 4h history, {type(exc).__name__}: {exc}")
        with self.lock:
            if self.frames.get(symbol) is frame:
                self.cold.pop(symbol, None)
                # The candle that closed while the node was down or this coin cold is
                # actionable until the next one closes, and no close() screens it.
                if rows and frame.last_open == last:
                    self.pending += self._once(symbol, frame)
            if not frame.initialized:
                self.errors.append(f"{symbol}: {len(rows)} candles of history left it cold")

    def read_leader(self, now: float) -> None:
        """Add BTC's 4h candles closed since the last read; a failure leaves its line absent."""
        last4 = int(now) // _slow.H4 * _slow.H4 - _slow.H4
        newest = max(self.leader.bars, default=None)
        if newest == last4:
            return
        count = _slow.KEEP if newest is None else min((last4 - newest) // _slow.H4, _slow.KEEP)
        try:
            for t, _o, high, _lo, close, _v in self._candles(_slow.LEADER, last4, _slow.H4, count):
                self.leader.add(t, high, close)
        except Exception as exc:
            with self.lock:
                self.errors.append(f"{_slow.LEADER}: no 4h history, {type(exc).__name__}: {exc}")
            return
        readings = self.leader.readings()
        with self.lock:
            self.leader_new = readings or None

    def _candles(self, raw: str, last: int, step: int, count: int) -> list:
        """The `count` closed candles of `step` seconds up to the one opening at `last`."""
        start = last - (count - 1) * step
        rows: list = []
        while start <= last:
            got = self._wait(self._klines(raw, start, step // 60))
            page = [k for k in got if start <= k[0] <= last]
            if not page:
                break
            rows += page
            start = page[-1][0] + step
        return rows

    def close(self, now: float, *, final: bool = True) -> bool:
        """Fold each warm coin's candles since its last and screen the one that just closed.
        True when some coin's newest candle was not served yet, so the read is tried again;
        on the `final` read such a coin is counted stale."""
        last = int(now) // STEP * STEP - STEP
        with self.lock:
            want = {s: (self.raw[s], f) for s, f in self.frames.items() if s not in self.cold}
        asks = {s: (raw, f.last_open + STEP) for s, (raw, f) in want.items()}
        reads = self._wait(self._many(asks))
        late = False
        with self.lock:
            for symbol, rows in reads.items():
                frame = want[symbol][1]
                if self.frames.get(symbol) is not frame:
                    continue
                before = frame.last_open
                for row in rows:
                    if row[0] <= last:
                        frame.update_raw(*row)
                        self.folded += frame.fresh
                late |= frame.last_open < last
                self.stale += final and frame.last_open < last
                if before != last == frame.last_open and frame.fresh:
                    self.pending += self._once(symbol, frame)
        return late

    def _once(self, symbol: str, frame: Frame) -> list[dict[str, Any]]:
        """`screen` on the frame's last candle unless it was screened before, restarts included."""
        if not frame.initialized or self.screened.get(symbol, -1) >= frame.last_open:
            return []
        self.screened[symbol] = frame.last_open
        return self.screen(symbol, frame)

    def _wait(self, coroutine: Any) -> Any:
        if self.loop is None:
            self.loop = asyncio.new_event_loop()
        if self.http is None:
            self.http = httpx.AsyncClient(timeout=20)
        return self.loop.run_until_complete(coroutine)

    async def _klines(self, raw: str, start: int, minutes: int = STEP // 60) -> list:
        return await self._market().klines(Fetcher(self.http), raw, minutes, start)

    async def _many(self, asks: dict[str, tuple[str, int]]) -> dict[str, list]:
        fetch, m = Fetcher(self.http, concurrency=16), self._market()
        reads = [m.klines(fetch, raw, STEP // 60, start) for raw, start in asks.values()]
        got = await asyncio.gather(*reads, return_exceptions=True)
        return {s: rows for s, rows in zip(asks, got, strict=True) if isinstance(rows, list)}

    def _market(self) -> Any:
        if self.market is None:
            raise RuntimeError("the screener reads klines only with feed 'rest'")
        return self.market


def _next_close(now: float) -> float:
    return (int(now) // STEP + 1) * STEP


def _symbol(bar: Bar) -> str:
    return bar.bar_type.instrument_id.symbol.value
