"""The `room` rule's market gauges as read-only `Actor`s, each publishing on its topic.

Each reads a venue's public REST on a worker thread and publishes from the
event loop on its next timer tick, so a slow venue never blocks a handler and
the bus is only touched from the loop. A payload carries `at` (ms); a reader
treats an old one as no reading, never as the last good one.
"""

from __future__ import annotations

import json
import string
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict
from datetime import timedelta
from typing import Any

from nautilus_trader.common.actor import Actor
from nautilus_trader.config import ActorConfig

from . import market

UNIVERSE = "room.universe"
MOOD = "room.mood"
FLUSH = "room.flush"
BTC = "room.btc"
BARS = "room.bars"
PERPS = "room.perps"
PUMP = "room.pump"
PERP_BARS = "room.perp_bars"


def channel(topic: str, scope: str) -> str:
    """`topic` as one room hears it: the bus is the node's, so two rooms on one topic
    would each take the other venue's universe and bars."""
    return f"{topic}.{scope}" if scope else topic


#: Public market data only. Binance's market-data host answers where its trading host
#: returns 451; set `GaugeConfig.base` for a Bybit mirror where its host returns 403.
BASES = {
    "binance": "https://data-api.binance.vision",
    "bybit": "https://api.bybit.com",
    "binance_futures": "https://fapi.binance.com",
}


def http_get(base: str, timeout: float = 20.0) -> market.Get:
    def get(path: str) -> object:
        # Binance lists symbols in Chinese, and urllib refuses a non-ASCII URL. Only
        # non-ASCII, spaces and control characters are escaped; an ASCII URL is unchanged.
        url = urllib.parse.quote(base + path, safe=string.punctuation)
        request = urllib.request.Request(url, headers={"User-Agent": "till-infinity"})
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            return json.loads(reply.read())

    return get


class GaugeConfig(ActorConfig, frozen=True):
    #: Whose public data: `binance` or `bybit`, and for the perp gauges `binance_futures`.
    #: Mood, flush and BTC are defined on Binance's spot market whichever venue trades.
    source: str = "binance"
    #: Seconds between timer ticks; each tick publishes a finished read and may start one,
    #: so each hand-off in the hourly scan waits up to one tick. At least 5.
    tick: float = 60.0
    #: The REST host, when not the source's default in `BASES`.
    base: str = ""
    #: Flush only: days to stay away after a flush day.
    stay_days: int = 7
    pool_low: float = market.POOL_LOW
    pool_high: float = market.POOL_HIGH
    liquid: float = market.LIQUID
    small_high: float = market.SMALL_HIGH
    #: The hosting room's id, which `channel` adds to the topic; empty publishes it bare.
    scope: str = ""


class _Polled(Actor):
    topic = ""

    def __init__(self, config: GaugeConfig) -> None:
        super().__init__(config)
        self._cfg = config
        self._get = http_get(config.base or BASES[config.source])
        self._pool: ThreadPoolExecutor | None = None
        self._running: Future | None = None
        self._last_ms = 0
        self._tried_ms = 0
        self.screen = market.Screen(
            config.pool_low, config.pool_high, config.liquid, config.small_high
        )

    def on_start(self) -> None:
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"room-{self.topic}")
        self.clock.set_timer(
            name=f"{self.topic}-{self.id}",
            interval=timedelta(seconds=max(5.0, self._cfg.tick)),
            callback=lambda _event: self._tick(),
        )
        self._tick()

    def on_stop(self) -> None:
        self.clock.cancel_timers()
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)

    def _tick(self) -> None:
        now = self.clock.timestamp_ns() // 1_000_000
        if self._running is not None and self._running.done():
            done, self._running = self._running, None
            try:
                payload = done.result()
            except Exception as exc:
                self.log.warning(f"{self.topic}: could not read the market: {exc}")
            else:
                self._last_ms = now
                payload = self.settle(payload)
                self.msgbus.publish(
                    topic=channel(self.topic, self._cfg.scope), msg={**payload, "at": now}
                )
        if self._running is None and self._pool is not None and self.due(now):
            self._tried_ms = now
            self._running = self._pool.submit(self.read, now)

    def due(self, now_ms: int) -> bool:
        raise NotImplementedError

    def settle(self, payload: dict[str, Any]) -> dict[str, Any]:
        return payload

    def read(self, now_ms: int) -> dict[str, Any]:
        raise NotImplementedError


class UniverseScreen(_Polled):
    """The pool of small USDT coins, hourly, a minute after the hour closes."""

    topic = UNIVERSE

    def due(self, now_ms: int) -> bool:
        hour = now_ms // market.HOUR_MS
        return hour > self._tried_ms // market.HOUR_MS and now_ms % market.HOUR_MS >= AFTER_MS

    def read(self, now_ms: int) -> dict[str, Any]:  # noqa: ARG002 - one signature for all four
        pairs = (market.bybit_pairs if self._cfg.source == "bybit" else market.binance_pairs)(
            self._get
        )
        return {"symbols": market.universe(pairs, self.screen), "source": self._cfg.source}


class MoodWatch(_Polled):
    """Share of liquid USDT coins up over seven days, every 30 minutes."""

    topic = MOOD

    def due(self, now_ms: int) -> bool:
        return now_ms - self._tried_ms >= 30 * 60_000

    def read(self, now_ms: int) -> dict[str, Any]:  # noqa: ARG002 - one signature for all four
        pairs = market.binance_pairs(self._get)
        return {"mood": market.binance_mood(self._get, pairs, self.screen)}


class BtcWatch(_Polled):
    """BTC's 30-day and 7-day change, every 30 minutes."""

    topic = BTC

    def due(self, now_ms: int) -> bool:
        return now_ms - self._tried_ms >= 30 * 60_000

    def read(self, now_ms: int) -> dict[str, Any]:  # noqa: ARG002 - one signature for all four
        return asdict(market.binance_btc(self._get))


class FlushWatch(_Polled):
    """The flush stay-away, once per UTC day from 00:05, and hourly after a failed read."""

    topic = FLUSH
    #: The market watch's name for this day, in its cached state.
    said = "flush_day"

    def settle(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Hold a found day to its `until` across re-reads and restarts; the node cache keeps it."""
        key = f"room-{self.topic}-latch-{self._cfg.scope}"
        raw = self.cache.get(key)
        held = json.loads(raw) if raw else self._announced()
        out = market.latch(payload, held)
        if out.get("on"):
            keep = {k: out.get(k) for k in ("last", "share", "until")}
            self.cache.add(key, json.dumps(keep).encode())
        if out.get("on") and not payload.get("on"):
            self.log.info(
                f"{self.topic}: holding {out['last']} until {out['until']}, re-read lost it"
            )
        return out

    def _announced(self) -> dict[str, Any] | None:
        """A day the market watch already announced, for a node that ran before the latch."""
        raw = self.cache.get(f"room-watch-{self._cfg.scope}")
        day = json.loads(raw).get(self.said) if raw else None
        return market.held(day, self._cfg.stay_days) if day else None

    def due(self, now_ms: int) -> bool:
        day = (now_ms - 5 * 60_000) // market.DAY_MS
        fresh = (self._last_ms - 5 * 60_000) // market.DAY_MS == day and self._last_ms > 0
        return not fresh and now_ms - self._tried_ms >= 60 * 60_000

    def read(self, now_ms: int) -> dict[str, Any]:
        at = now_ms - 5 * 60_000
        pairs = market.binance_pairs(self._get)
        flush = market.binance_flush(self._get, pairs, at, self._cfg.stay_days, self.screen)
        return asdict(flush)


class PumpWatch(FlushWatch):
    """The short side's stay-away: a day on which the small coins' highs rose together."""

    topic = PUMP
    said = "pump_day"

    def read(self, now_ms: int) -> dict[str, Any]:
        at = now_ms - 5 * 60_000
        pairs = market.binance_pairs(self._get)
        pump = market.binance_flush(
            self._get, pairs, at, self._cfg.stay_days, self.screen, rise=True
        )
        return asdict(pump)


class PerpScreen(UniverseScreen):
    """The short side's pool of USDT and USDC perps under `contracts`, and under `listed`
    every trading one, for the long side's choice of market."""

    topic = PERPS

    def read(self, now_ms: int) -> dict[str, Any]:  # noqa: ARG002 - one signature for all four
        source = self._cfg.source if self._cfg.source == "binance_futures" else "bybit"
        every = (market.binance_perps if source == "binance_futures" else market.bybit_perps)(
            self._get
        )
        found = market.perp_universe(every, self.screen)
        listed = [asdict(c) for c in every if c.trading and c.settle in market.PERP_SETTLES]
        return {"contracts": [asdict(c) for c in found], "listed": listed, "source": source}


GAUGES: tuple[type[_Polled], ...] = (UniverseScreen, MoodWatch, BtcWatch, FlushWatch)
#: Hosted beside `GAUGES` only while the short side runs.
PERP_GAUGES: tuple[type[_Polled], ...] = (PumpWatch, PerpScreen)


#: Seconds between kline requests across all of a sweep's workers: 10 a second, about
#: 1,200 weight a minute on Binance against its 6,000, and 50 per 5 s on Bybit against 600.
PACE = 0.1
#: Kline requests in flight at once; `PACE` still spaces their starts.
WORKERS = 4
#: Milliseconds after the hour before the universe is read and the scan begins: the venues
#: serve the closed hour's bar within seconds of the close.
AFTER_MS = 15_000
#: Seconds to wait after the venue says slow down, doubling, then the coin waits an hour.
BACKOFF = (10.0, 20.0, 40.0)


class BarSweep(_Polled):
    """Every wanted coin's closed hourly bars, by REST, once an hour from the venue that trades.

    One worker thread, one request at a time, paced and backing off, so hundreds of
    coins cost no websocket streams and a few seconds of one core an hour. A coin is
    fetched from its last bar on; one never seen gets `history` hours.
    """

    topic = BARS

    def __init__(self, config: GaugeConfig, history: int = 2000) -> None:
        super().__init__(config)
        self.history = history
        #: `{symbol: last bar open ms, or 0}`, replaced whole by `want` from the loop.
        self.wanted: dict[str, int] = {}
        self._wanted_hour = -1
        self._klines = market.bybit_klines if config.source == "bybit" else market.binance_klines
        self._lock = threading.Lock()
        self._next_at = 0.0

    def want(self, wanted: dict[str, int], now_ms: int) -> None:
        self.wanted = dict(wanted)
        self._wanted_hour = now_ms // market.HOUR_MS
        self._tick()

    def due(self, now_ms: int) -> bool:
        hour = now_ms // market.HOUR_MS
        return self._wanted_hour == hour and self._tried_ms // market.HOUR_MS < hour

    def read(self, now_ms: int) -> dict[str, Any]:
        end = market.last_closed(now_ms)
        asks = {}
        for symbol, last in self.wanted.items():
            start = last + market.HOUR_MS if last else end - (self.history - 1) * market.HOUR_MS
            if start <= end:
                asks[symbol] = start
        fetch = lambda kv: self._fetch(kv[0], kv[1], end)  # noqa: E731
        with ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix=f"{self.topic}-k") as pool:
            got = dict(zip(asks, pool.map(fetch, asks.items()), strict=True))
        bars = {symbol: rows for symbol, rows in got.items() if rows}
        failed = [symbol for symbol, rows in got.items() if rows is None]
        return {"bars": bars, "hour": end, "failed": failed}

    def _pace(self) -> None:
        """Space request starts `PACE` apart across the workers."""
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next_at)
            self._next_at = start + PACE
        time.sleep(max(0.0, start - now))

    def _fetch(self, symbol: str, start: int, end: int) -> list[market.Row] | None:
        for wait in (*BACKOFF, None):
            self._pace()
            try:
                return self._klines(self._get, symbol, start, end)
            except urllib.error.HTTPError as exc:
                if exc.code not in (418, 429) or wait is None:
                    return None
            except market.SlowDownError:
                if wait is None:
                    return None
            except Exception:
                return None
            time.sleep(wait)
        return None


class PerpSweep(BarSweep):
    """`BarSweep` over the linear perps, on its own topic so spot and perp bars never mix."""

    topic = PERP_BARS

    def __init__(self, config: GaugeConfig, history: int = 2000) -> None:
        super().__init__(config, history)
        if config.source == "binance_futures":
            self._klines = lambda get, symbol, start, end: market.binance_klines(
                get, symbol, start, end, path="/fapi/v1/klines"
            )
        else:
            self._klines = lambda get, symbol, start, end: market.bybit_klines(
                get, symbol, start, end, category="linear"
            )
