"""`room`: a long-only spot rule on small-cap USDT pairs, scanning hourly closed bars.

Two shapes. **A**, a quiet base waking up: the week before the last four hours
moved within 15% on quiet volume, and the close breaks its high on a volume
burst. **A2**, a coin back at the floor of a recent pump. A shape is bought
only when the coin and the market fit the `taste`, and the regime gates allow.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from nautilus_trader.common.component import LiveClock
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType, OrderBookDeltas
from nautilus_trader.model.enums import BookAction, OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from ...risk.room import actors
from ...risk.room.market import btc_size
from .. import _spot  # noqa: F401 - before `_record`, which cannot be imported first
from .._record import guarded, refusal
from .._sizing import quantity_for
from ._book import book_view
from ._calls import Call, Calls, Rules

HOUR_MS = 3_600_000
RULE = "room"


# ---- the signal, pure over hourly bars, oldest first, the last one closed ----


def _sum(a: Sequence[float], lo: int, hi: int) -> float:
    total = 0.0
    for k in range(max(0, lo), hi + 1):
        total += a[k]
    return total


def _argmax(a: Sequence[float], lo: int, hi: int) -> int:
    j = lo
    for k in range(lo, hi + 1):
        if a[k] > a[j]:
            j = k
    return j


def _argmin(a: Sequence[float], lo: int, hi: int) -> int:
    j = lo
    for k in range(lo, hi + 1):
        if a[k] < a[j]:
            j = k
    return j


def shapes(
    high: Sequence[float], low: Sequence[float], close: Sequence[float], qv: Sequence[float]
) -> list[str]:
    """Which of A and A2 the last closed hour shows. `qv` is quote volume.

    Sums run left to right, as the measured implementation's did, so an exact
    threshold compares the same float. Needs 721 bars.
    """
    i = len(close) - 1
    if i < 720:
        return []
    c = close[i]
    avg30 = _sum(qv, i - 719, i) / 30
    out = []
    bh = high[_argmax(high, i - 171, i - 4)]
    bl = low[_argmin(low, i - 171, i - 4)]
    bvol = _sum(qv, i - 171, i - 4) / 7
    if (
        bh / bl - 1 <= 0.15
        and bvol <= 0.8 * avg30
        and c > bh
        and _sum(qv, i - 3, i) >= 3 * bvol / 6
        and c / bh - 1 <= 0.08
    ):
        out.append("A")
    fi, pi = _argmin(low, i - 527, i - 48), _argmax(high, i - 335, i - 48)
    floor, peak = low[fi], high[pi]
    low24 = low[_argmin(low, i - 23, i)]
    if (
        pi > fi
        and peak / floor >= 1.35
        and floor * 0.97 <= c <= floor * 1.08
        and low24 >= floor * 0.97
        and _sum(qv, i - 23, i) <= 1.2 * avg30
    ):
        out.append("A2")
    return out


@dataclass(frozen=True, slots=True)
class Taste:
    #: Last 24h quote volume over the average day of the last seven.
    volx: float
    #: Median daily quote volume over about 30 days.
    size: float
    #: Biggest rise of a day's high over the prior week's low, in the 60 days before last week.
    bigpump: float


def taste(high: Sequence[float], low: Sequence[float], qv: Sequence[float]) -> Taste | None:
    i = len(qv) - 1
    if i < 168:
        return None
    volx = _sum(qv, i - 23, i) / (_sum(qv, i - 167, i) / 7)
    days = sorted(_sum(qv, k - 23, k) for k in range(max(23, i - 720), i + 1, 24))
    m = len(days) // 2
    size = days[m] if len(days) % 2 else (days[m - 1] + days[m]) / 2
    bigpump = 0.0
    for k in range(max(i - 24 * 67, 168), i - 24 * 7, 24):
        top = max(high[max(0, k) : k + 24])
        bottom = min(low[max(0, k - 168) : k])
        bigpump = max(bigpump, top / bottom - 1)
    return Taste(volx=volx, size=size, bigpump=bigpump)


def misses(
    mood: float | None, t: Taste | None, flush_on: bool | None, flush_rule: bool
) -> list[str]:
    """The checks a signal fails; empty when it fits. `flush_on` None is unmeasured."""
    off = []
    if flush_rule and flush_on is not False:
        off.append("flush" if flush_on else "flush_unmeasured")
    if mood is None or not mood >= 0.35:
        off.append("mood")
    if t is None:
        off.append("history")
    else:
        if not t.size < 3e6:
            off.append("size")
        if not t.volx < 1.2:
            off.append("volx")
        if not t.bigpump < 1.0:
            off.append("bigpump")
    return off


@dataclass(slots=True)
class Throttle:
    """A rule fires on a coin at most once per `gap` hours and `most` times per `window`."""

    gap: int = 168
    window: int = 720
    most: int = 2
    seen: dict[str, list[int]] = field(default_factory=dict)

    def allow(self, key: str, hour: int) -> bool:
        kept = [h for h in self.seen.get(key, []) if hour - h < self.window]
        self.seen[key] = kept
        if (kept and hour - kept[-1] < self.gap) or len(kept) >= self.most:
            return False
        kept.append(hour)
        return True


def zone(price: float) -> tuple[float, float]:
    """`price / 1.036 .. price`, at five significant figures."""
    return float(f"{price / 1.036:.5g}"), float(f"{price:.5g}")


# ---- the strategy ----


class RoomConfig(StrategyConfig, frozen=True):
    #: The anchor: BTCUSDT on this venue. Its id names the venue and the symbol spelling.
    instrument_id: InstrumentId
    #: This rule's share of the account; the call's loss is capped inside it.
    allocation: float = 1.0
    capital: float = 500.0
    loss: float = 10.0
    max_notional: float = 0.25
    max_open: int = 4
    scanner_max_open: int = 3
    target_a: float = 0.15
    target_a2: float = 0.30
    stop_below: float = 0.07
    fill_hours: float = 24.0
    max_hold_days: float = 14.0
    trail_after: float = 0.15
    trail: float = 0.10
    partial: float = 0.5
    partial_at: float = 0.10
    drawdown: float = 0.25
    flush_rule: bool = True
    btc_filter: bool = True
    bounce_size: float = 0.33
    #: The screened pool is cut to this many coins. See the PR for why 400.
    max_symbols: int = 400
    #: Hourly bars kept per coin: the taste reads 1,777 back.
    history: int = 2000
    #: Exits are managed on this clock's bars; `1-HOUR` manages on the scan bars.
    manage_step: str = "1-MINUTE"
    #: Minutes after the hour the scan runs, once every coin's bar has closed.
    scan_delay_min: int = 3
    #: Run the four gauge actors inside this strategy. A backtest publishes them itself.
    host_gauges: bool = True
    #: Sells are cut by this share for a fee taken in the coin.
    sell_haircut: float = 0.0015
    book_depth: int = 500
    #: Coins watched from the start and never dropped. A backtest names them, since
    #: it cannot fetch the history a coin entering the screen needs.
    track: tuple[str, ...] = ()


@dataclass(slots=True)
class _Coin:
    ts: list[int] = field(default_factory=list)
    high: list[float] = field(default_factory=list)
    low: list[float] = field(default_factory=list)
    close: list[float] = field(default_factory=list)
    qv: list[float] = field(default_factory=list)

    def add(self, bar: Bar, keep: int) -> bool:
        ts = int(bar.ts_event)
        if self.ts and ts <= self.ts[-1]:
            return False
        qv = getattr(bar, "quote_volume", None)
        close = float(bar.close)
        # Only Binance bars carry the quote volume; elsewhere it is estimated.
        volume = float(qv) if qv is not None else float(bar.volume) * close
        for series, value in (
            (self.ts, ts), (self.high, float(bar.high)), (self.low, float(bar.low)),
            (self.close, close), (self.qv, volume),
        ):  # fmt: skip
            series.append(value)
            if len(series) > keep:
                del series[0]
        return True


class _Sized:
    """One instrument of this many-instrument rule, as `quantity_for` reads a strategy.

    `risk` 1 against the quote balance, capped by `max_risk_money`, makes the
    budget the call's loss in money, so `lots` returns that loss over the stop.
    """

    def __init__(self, strategy: Strategy, instrument: Any, loss: float) -> None:
        self.cache, self.portfolio, self.log = strategy.cache, strategy.portfolio, strategy.log
        self.instrument = instrument
        self.config = _Budget(instrument.id, loss, float(strategy.config.allocation))


@dataclass(frozen=True, slots=True)
class _Budget:
    instrument_id: InstrumentId
    max_risk_money: float
    allocation: float
    risk: float = 1.0
    floor_to_min: float = 0.0


class Room(Strategy):
    def __init__(self, config: RoomConfig) -> None:
        super().__init__(config)
        c = config
        self.calls = Calls(
            self,
            Rules(
                loss=c.loss, max_notional=c.max_notional, max_open=c.max_open,
                stop_below=c.stop_below, fill_hours=c.fill_hours, max_hold_days=c.max_hold_days,
                trail_after=c.trail_after, trail=c.trail, partial=c.partial,
                partial_at=c.partial_at, capital=c.capital, drawdown=c.drawdown,
            ),
            RULE,
            sell_haircut=c.sell_haircut,
        )  # fmt: skip
        self.throttle = Throttle()
        self.coins: dict[str, _Coin] = {}
        self.screened: list[str] = []
        self.gauges: dict[str, dict] = {}
        self.signals: list[dict] = []
        self._pending: dict[str, dict] = {}
        self._hosted: list[Any] = []
        self.instrument = None
        anchor = c.instrument_id
        self._venue = anchor.venue
        self._suffix = anchor.symbol.value.removeprefix("BTCUSDT")

    def quantity(self, instrument: Any, loss: float, distance: float, price: float):
        """Units that lose `loss` over `distance`, through the shared path, inside the cash."""
        return quantity_for(self._sized(instrument, loss), distance, price=price)

    def _sized(self, instrument: Any, loss: float) -> _Sized:
        return _Sized(self, instrument, loss)

    # ---- wiring ----

    def on_start(self) -> None:
        if not self.config.instrument_id.symbol.value.startswith("BTCUSDT"):
            # One scanner per venue, anchored on BTC: a desk on any other symbol would be a second.
            self.log.error(f"room runs on BTCUSDT only, not {self.config.instrument_id}")
            self.stop()
            return
        self.instrument = self.cache.instrument(self.config.instrument_id)
        self.calls.restore(self.cache.get(self._key("calls")))
        raw = self.cache.get(self._key("throttle"))
        if raw:
            self.throttle.seen = {k: list(v) for k, v in json.loads(raw).items()}
        for topic, handler in (
            (actors.UNIVERSE, self._on_universe),
            (actors.MOOD, self._gauge(actors.MOOD)),
            (actors.BTC, self._gauge(actors.BTC)),
            (actors.FLUSH, self._gauge(actors.FLUSH)),
        ):
            self.msgbus.subscribe(topic=topic, handler=handler)
        if self.config.host_gauges:
            self._host()
        self.clock.set_timer(
            name=f"room-scan-{self.id}",
            interval=timedelta(hours=1),
            start_time=self._next_scan(),
            callback=self.scan,
        )
        for symbol in self.config.track:
            self._watch(self._id(symbol))
        for trade in self.calls.trades.values():
            self._watch(InstrumentId.from_str(trade.instrument), manage=True)

    def _key(self, what: str) -> str:
        return f"room.{what}.{self.id}"

    def _next_scan(self):
        import pandas as pd

        now = self.clock.utc_now()
        at = now.floor("h") + pd.Timedelta(minutes=self.config.scan_delay_min)
        return at if at > now else at + pd.Timedelta(hours=1)

    def _host(self) -> None:
        """Run the gauges here, each on its own clock, when no node registers them."""
        if not isinstance(self.clock, LiveClock):
            self.log.warning("room: the gauges run live only; a backtest publishes its own")
            return
        # Nautilus spells a Bybit spot pair `BTCUSDT-SPOT`, a Binance one `BTCUSDT`.
        source = "bybit" if self._suffix == "-SPOT" else "binance"
        for kind in actors.GAUGES:
            gauge = kind(
                actors.GaugeConfig(
                    component_id=f"{kind.__name__}-{self.id}",
                    source=source if kind is actors.UniverseScreen else "binance",
                )
            )
            gauge.register_base(
                portfolio=self.portfolio, msgbus=self.msgbus, cache=self.cache, clock=LiveClock()
            )
            gauge.start()
            self._hosted.append(gauge)

    def _gauge(self, topic: str):
        def take(payload: dict) -> None:
            self.gauges[topic] = payload

        return take

    def _id(self, symbol: str) -> InstrumentId:
        return InstrumentId.from_str(f"{symbol}{self._suffix}.{self._venue}")

    def _hourly(self, iid: InstrumentId) -> BarType:
        return BarType.from_str(f"{iid}-1-HOUR-LAST-EXTERNAL")

    def _manager(self, iid: InstrumentId) -> BarType:
        return BarType.from_str(f"{iid}-{self.config.manage_step}-LAST-EXTERNAL")

    def _watch(self, iid: InstrumentId, *, manage: bool = False) -> None:
        if self.cache.instrument(iid) is None:
            self.request_instrument(iid)
        if manage and self.config.manage_step != "1-HOUR":
            self.subscribe_bars(self._manager(iid))
            return
        if str(iid) in self.coins:
            return
        self.coins[str(iid)] = _Coin()
        bar_type = self._hourly(iid)
        self.subscribe_bars(bar_type)
        if isinstance(self.clock, LiveClock):
            start = self.clock.utc_now() - timedelta(hours=self.config.history + 1)
            self.request_bars(bar_type, start=start)

    def _on_universe(self, payload: dict) -> None:
        symbols = list(payload.get("symbols") or ())
        keep = [s for s in symbols if str(self._id(s)) in self.coins]
        fresh = [s for s in symbols if str(self._id(s)) not in self.coins]
        self.screened = (keep + fresh)[: self.config.max_symbols]
        self.gauges[actors.UNIVERSE] = payload
        wanted = {str(self._id(s)) for s in self.screened}
        for symbol in self.screened:
            self._watch(self._id(symbol))
        kept = wanted | {str(self._id(s)) for s in self.config.track} | set(self.calls.trades)
        for key in [k for k in self.coins if k not in kept]:
            self.unsubscribe_bars(self._hourly(InstrumentId.from_str(key)))
            del self.coins[key]

    # ---- data ----

    def on_historical_data(self, data: Any) -> None:
        if isinstance(data, Bar):
            self.on_bar(data)
        elif isinstance(data, OrderBookDeltas):
            self._on_book(data)

    @guarded
    def on_bar(self, bar: Bar) -> None:
        iid = bar.bar_type.instrument_id
        hourly = bar.bar_type.spec.timedelta == timedelta(hours=1)
        if hourly:
            coin = self.coins.get(str(iid))
            if coin is not None:
                coin.add(bar, self.config.history)
        if hourly == (self.config.manage_step == "1-HOUR"):
            self.calls.manage(iid, float(bar.high), float(bar.close))
            self.calls.check_halt()

    def on_order_filled(self, event: Any) -> None:
        if self.calls.owns(event.client_order_id):
            self.calls.on_filled(event)
            self._unwatch_closed()

    def on_order_canceled(self, event: Any) -> None:
        self._done(event)

    def on_order_expired(self, event: Any) -> None:
        self._done(event)

    def on_order_rejected(self, event: Any) -> None:
        self._done(event)

    def on_order_denied(self, event: Any) -> None:
        self._done(event)

    def _done(self, event: Any) -> None:
        if self.calls.owns(event.client_order_id):
            self.calls.on_done(event)
            self._unwatch_closed()

    def _unwatch_closed(self) -> None:
        if self.config.manage_step == "1-HOUR":
            return
        for trade in self.calls.closed[-4:]:
            iid = InstrumentId.from_str(trade.instrument)
            if trade.instrument not in self.calls.trades:
                self.unsubscribe_bars(self._manager(iid))

    # ---- the scan ----

    def _fresh(self, topic: str, now_ms: int, hours: float) -> dict | None:
        payload = self.gauges.get(topic)
        if payload is None or now_ms - int(payload.get("at", 0)) > hours * HOUR_MS:
            return None
        return payload

    def gates(self, now_ms: int) -> tuple[str, float, float | None, bool | None]:
        """Why the market is closed to new calls this hour, the size, the mood and the flush."""
        cfg = self.config
        flush = self._fresh(actors.FLUSH, now_ms, 48)
        flush_on = None if flush is None else bool(flush.get("on"))
        if cfg.flush_rule and flush_on is not False:
            return ("flush" if flush_on else "flush_unmeasured"), 0.0, None, flush_on
        size = 1.0
        if cfg.btc_filter:
            b = self._fresh(actors.BTC, now_ms, 1)
            if b is None:
                return "btc_unmeasured", 0.0, None, flush_on
            from ...risk.room.market import Btc

            size = btc_size(Btc(float(b["d30"]), float(b["d7"])), cfg.bounce_size)
            if not size:
                return "btc", 0.0, None, flush_on
        m = self._fresh(actors.MOOD, now_ms, 1)
        mood = None if m is None or m.get("mood") is None else float(m["mood"])
        if mood is None or not mood >= 0.35:
            return "mood", size, mood, flush_on
        return "", size, mood, flush_on

    @guarded
    def scan(self, _event: Any) -> None:
        now = self.clock.timestamp_ns() // 1_000_000
        hour = now // HOUR_MS
        closed_at = hour * HOUR_MS * 1_000_000
        shut, size, mood, flush_on = self.gates(now)
        if shut:
            self.log.info(f"room: not looking this hour ({shut})")
            return
        if self._fresh(actors.UNIVERSE, now, 2) is None:
            self.log.info("room: no screened universe this hour")
            return
        found = []
        for symbol in self.screened:
            coin = self.coins.get(str(self._id(symbol)))
            if coin is None or not coin.ts or coin.ts[-1] != closed_at:
                continue
            found.extend(
                (symbol, rule, coin) for rule in shapes(coin.high, coin.low, coin.close, coin.qv)
            )
        taken = 0
        for symbol, rule, coin in found:
            if not self.throttle.allow(f"{rule}:{symbol}", hour):
                continue
            iid = self._id(symbol)
            t = taste(coin.high, coin.low, coin.qv)
            off = misses(mood, t, flush_on, self.config.flush_rule)
            full = self.calls.live("scanner") + taken >= self.config.scanner_max_open
            price = coin.close[-1]
            source = f"scanner {rule}{' bounce' if size < 1 else ''}"
            record = {
                "hour": hour, "symbol": symbol, "shape": rule, "price": price, "size": size,
                "mood": mood, "taken": not off and not full, "full": full, "off": off,
                **({} if t is None else {"volx": t.volx, "daily": t.size, "bigpump": t.bigpump}),
            }  # fmt: skip
            self.signals.append(record)
            self._ask_book(iid, record)
            if off or full:
                continue
            taken += 1
            lo, hi = zone(price)
            target = self.config.target_a if rule == "A" else self.config.target_a2
            why = self.calls.place(Call(iid, lo, hi, target, source, size), price)
            if why:
                self.log.info(f"room: {symbol} {rule} not bought: {why}")
                refusal(self, rule=RULE, why=why, side=1, symbol=symbol, signal=rule)
            else:
                self._watch(iid, manage=True)
        self.cache.add(self._key("throttle"), json.dumps(self.throttle.seen).encode())
        self.log.info(f"room: {len(self.screened)} coins, {len(found)} shapes, {taken} taken")

    # ---- the book beside a signal ----

    def _ask_book(self, iid: InstrumentId, record: dict) -> None:
        self._pending[str(iid)] = record
        if isinstance(self.clock, LiveClock):
            self.request_order_book_snapshot(iid, limit=self.config.book_depth)
            self.clock.set_time_alert(
                name=f"room-book-{iid}-{record['hour']}",
                alert_time=self.clock.utc_now() + timedelta(seconds=20),
                callback=lambda _event: self._record(str(iid), None),
            )
        else:
            self._record(str(iid), None)

    def _on_book(self, deltas: OrderBookDeltas) -> None:
        bids, asks = [], []
        for d in deltas.deltas:
            if d.action == BookAction.CLEAR:
                continue
            level = (float(d.order.price), float(d.order.size))
            (bids if d.order.side == OrderSide.BUY else asks).append(level)
        key = str(deltas.instrument_id)
        record = self._pending.get(key)
        if record is not None:
            self._record(key, book_view(bids, asks, float(record["price"])))

    def _record(self, key: str, book: dict | None) -> None:
        record = self._pending.pop(key, None)
        if record is None:
            return
        if book:
            record.update(book)
        detail = " ".join(f"{k}={v}" for k, v in record.items() if k not in ("hour",))
        self.log.info(f"room signal: {detail}")
        refusal(
            self,
            rule=RULE,
            why="signal" if record["taken"] else ",".join(record["off"]) or "full",
            side=1,
            **{k: v for k, v in record.items() if k not in ("off",)},
        )

    def on_stop(self) -> None:
        for gauge in self._hosted:
            gauge.stop()
        # Calls, their stops and targets stay; only the cache keeps the record.
        self.cache.add(self._key("throttle"), json.dumps(self.throttle.seen).encode())
