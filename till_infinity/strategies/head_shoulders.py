"""Head and shoulders and its inverse as a public trading guide states them, on any perp or pair.

Short a top on a close through the neckline, long an inverse; stop beyond the head, target the
head's height from the neckline. `quant-research` `research/docs/head-shoulders.md`: it did not
survive deflation, so it is off unless named in `TRADING_STRATEGIES`.
"""

from __future__ import annotations

import json
import math
from collections import deque
from decimal import Decimal
from typing import Any

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators.base import Indicator
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, OrderType, PriceType, TimeInForce
from nautilus_trader.model.events import (
    OrderDenied,
    OrderRejected,
    PositionClosed,
    PositionOpened,
)
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import CurrencyPair
from nautilus_trader.trading.strategy import Strategy

from ..facts.shoulders import (
    GAP_SHARE,
    REACH,
    TOLERANCE,
    Pattern,
    Shoulders,
    weekday_underlying,
    weekend,
)
from ..risk.shoulders import KEY, Halt
from ..utils import topics
from . import _signal as sig
from ._booking import rule_of_id
from ._exit import stand_down, submit_protected
from ._record import decision, guarded, refusal, risk_money
from ._sizing import quantity_for
from ._spot import emulation, exit_quantity, spot
from ._warm import warm

RULE = "head_shoulders"
NS = 1_000_000
VOLUME_LOOK = 20
STOPS = ("head", "shoulder")
SESSIONS = ("auto", "always", "weekdays")
COUNTS = (
    "bars", "breaks", "entries", "declined", "unsized", "book_halt", "stale", "session",
    "spot_long_only", "past_stop", "past_target", "volume", "volume_unread", "cost",
    "spread_unread", "refused",
)  # fmt: skip


class HeadShouldersConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    bar_type: BarType
    trade_size: Decimal = Decimal(0)
    allocation: float = 1.0
    #: Share of equity lost at the stop.
    risk: float = 0.0025
    reach: int = REACH
    tolerance: float = TOLERANCE
    gap_share: float = GAP_SHARE
    #: `head` beyond the head, the guide's first; `shoulder` beyond the right shoulder.
    stop_at: str = "head"
    #: The target as a multiple of the head's height from the neckline; 1 is the measured move.
    target_height: float = 1.0
    #: `auto` keeps weekday hours for `facts.shoulders.WEEKDAY_UNDERLYINGS`, all hours otherwise.
    session: str = "auto"
    #: Refuse when two taker fees and the quoted spread exceed this share of the stop distance.
    max_cost_share: float = 0.25
    #: Off: the guide states no volume rule. On, the break bar's volume must exceed
    #: `volume_k` times the median of the 20 before it, and no volume to compare refuses.
    volume_confirm: bool = False
    volume_k: float = 1.5
    warm_bars: int = 500
    #: A break bar older than this many bar lengths at decision is stale data.
    stale_bars: float = 2.0
    halt_day_loss_r: float = 3.0
    halt_drawdown_r: float = 8.0
    halt_losers: int = 6
    halt_rejects: int = 3


def invalid(cfg: HeadShouldersConfig) -> str:
    """Why this config cannot run, or ""; checked at start, before any bar."""
    if cfg.stop_at not in STOPS:
        return f"stop_at {cfg.stop_at!r} is not one of {STOPS}"
    if cfg.session not in SESSIONS:
        return f"session {cfg.session!r} is not one of {SESSIONS}"
    if not cfg.target_height > 0 or not cfg.max_cost_share > 0 or cfg.reach < 1:
        return "target_height and max_cost_share must be above 0, reach at least 1"
    return ""


def weekdays(cfg: HeadShouldersConfig) -> bool:
    if cfg.session == "auto":
        return weekday_underlying(cfg.instrument_id.symbol.value)
    return cfg.session == "weekdays"


class Detector(Indicator):
    """`Shoulders` over closed bars, weekend bars dropped where the underlying closes.

    `found` holds the breaks of the latest bar only. A bar after a missing one passes its
    opening gap, so a closure is never a leg.
    """

    def __init__(self, cfg: HeadShouldersConfig) -> None:
        super().__init__([])
        self.cfg = cfg
        self.step_ms = int(cfg.bar_type.spec.timedelta.total_seconds() * 1000)
        self.weekdays = weekdays(cfg)
        self._build()

    def _build(self) -> None:
        cfg = self.cfg
        self.shoulders = Shoulders(cfg.reach, cfg.tolerance, cfg.gap_share)
        self.found: list[Pattern] = []
        self.volumes: deque[float] = deque(maxlen=VOLUME_LOOK + 1)
        self.last_open: int | None = None
        self.last_close = math.nan
        self.closed = 0

    def handle_bar(self, bar: Bar) -> None:
        step_ns = self.step_ms * NS
        opened = (bar.ts_event - 1) // step_ns * self.step_ms
        self.update_raw(
            opened,
            float(bar.open),
            float(bar.high),
            float(bar.low),
            float(bar.close),
            float(bar.volume),
        )

    def update_raw(self, opened: int, o: float, h: float, lo: float, c: float, v: float) -> None:
        """One closed bar that opened at `opened` UTC epoch ms; a repeat is ignored."""
        self.found = []
        if self.last_open is not None and opened <= self.last_open:
            return
        if self.weekdays and weekend(opened):
            self.closed += 1
            return
        jumped = self.last_open is not None and opened - self.last_open > self.step_ms
        self.found = self.shoulders.update(h, lo, c, o - self.last_close if jumped else 0.0)
        self.volumes.append(v)
        self.last_open, self.last_close = opened, c
        self._set_has_inputs(True)
        self._set_initialized(self.shoulders.bars > 2 * self.cfg.reach)

    def volume_ratio(self) -> float | None:
        """The last bar's volume over the median of the ones before it; None with none to read."""
        past = sorted(list(self.volumes)[:-1])
        if not past or not past[len(past) // 2] > 0:
            return None
        return self.volumes[-1] / past[len(past) // 2]

    def _reset(self) -> None:
        self._build()


class HeadShoulders(Strategy):
    def __init__(self, config: HeadShouldersConfig) -> None:
        super().__init__(config)
        self.instrument: Any = None
        self.detector = Detector(config)
        self.counts = dict.fromkeys(COUNTS, 0)

    def on_start(self) -> None:
        cfg = self.config
        self.instrument = self.cache.instrument(cfg.instrument_id)
        problem = invalid(cfg) or ("" if self.instrument else f"no instrument {cfg.instrument_id}")
        if problem:
            self.log.error(f"{RULE} refused to start: {problem}")
            refusal(self, rule=RULE, why="config", detail=problem)
            self.stop()
            return
        self.register_indicator_for_bars(cfg.bar_type, self.detector)
        self.subscribe_bars(cfg.bar_type)
        self.subscribe_quote_ticks(cfg.instrument_id)
        self._adopt()
        warm(self, cfg.bar_type, cfg.warm_bars)

    @guarded
    def on_bar(self, bar: Bar) -> None:
        if bar.bar_type != self.config.bar_type:
            return
        self.counts["bars"] += 1
        for pattern in self.detector.found:
            self.counts["breaks"] += 1
            self.decide(pattern, bar)

    def plan(self, p: Pattern) -> tuple[float, float]:
        """`(stop, target)` for a break: beyond the head or the shoulder, the measured move."""
        cfg = self.config
        stop = p.head if cfg.stop_at == "head" else p.shoulder
        return stop, p.neckline + p.side * cfg.target_height * p.height

    def decide(self, p: Pattern, bar: Bar) -> None:
        close = float(bar.close)
        stop, target = self.plan(p)
        rest, detail = self.rest(p, bar, close, stop, target)
        if rest:
            self._rest(rest, p.side, detail)
            return
        qty = quantity_for(self, abs(close - stop), price=close)
        if qty is None:
            self._rest("unsized", p.side, f"stop {stop:g} from {close:g}")
            return
        side = p.side
        tags = decision(
            self, rule=RULE, side=side, stop_distance=abs(close - stop), level=p.neckline,
            reason="inverse" if side > 0 else "top", target=target, height=p.height,
        )  # fmt: skip
        order = self.order_factory.market(
            self.config.instrument_id, OrderSide.BUY if side > 0 else OrderSide.SELL, qty, tags=tags
        )
        if (
            submit_protected(self, entry=order, side=side, qty=qty, stop=stop, target=target)
            is None
        ):
            self.counts["declined"] += 1
            return
        self.counts["entries"] += 1
        self.cache.add(self._plan_key(), json.dumps([side, stop, target]).encode())
        self.log.info(
            f"{side:+d} at {close:g}: neckline {p.neckline:g}, stop {stop:g}, target {target:g}"
        )
        sig.publish(self, entry_signal(self.instrument, self.interval(), side, close, stop, target))

    def rest(
        self, p: Pattern, bar: Bar, close: float, stop: float, target: float
    ) -> tuple[str, str]:
        """The first stand-aside that binds, and the value that bound it; ("", "") to trade."""
        return self.market_rest(bar) or self.trade_rest(p, close, stop, target) or ("", "")

    def market_rest(self, bar: Bar) -> tuple[str, str] | None:
        """The book's halt, stale data, a closed underlying."""
        cfg, now = self.config, self.clock.timestamp_ns()
        step = cfg.bar_type.spec.timedelta.total_seconds() * 1e9
        if halted := self.book().blocks(self.floating(), now // (86_400 * 10**9), risk_money(self)):
            return "book_halt", halted
        if now - bar.ts_event > cfg.stale_bars * step:
            return "stale", f"{(now - bar.ts_event) / step:.1f} bars old"
        if self.detector.weekdays and weekend(now // NS):
            return "session", "the underlying is closed"
        return None

    def trade_rest(
        self, p: Pattern, close: float, stop: float, target: float
    ) -> tuple[str, str] | None:
        """A side spot cannot take, a geometry the close already passed, volume, cost."""
        cfg = self.config
        if p.side < 0 and spot(self, cfg.instrument_id):
            return "spot_long_only", ""
        if p.side * (close - stop) <= 0:
            return "past_stop", f"close {close:g} stop {stop:g}"
        if p.side * (target - close) <= 0:
            return "past_target", f"close {close:g} target {target:g}"
        if cfg.volume_confirm:
            ratio = self.detector.volume_ratio()
            if ratio is None:
                return "volume_unread", "no volume to compare"
            if ratio <= cfg.volume_k:
                return "volume", f"{ratio:.2f}x the median"
        share = self.cost(close) / abs(close - stop)
        if share > cfg.max_cost_share:
            return "cost", f"{share:.2f} of the stop distance"
        return None

    def cost(self, close: float) -> float:
        """Two taker fees and the quoted spread, in price; the fees alone when no sane quote."""
        fees = 2 * float(self.instrument.taker_fee) * close
        quote = self.cache.quote_tick(self.config.instrument_id)
        if quote is not None:
            bid, ask = float(quote.bid_price), float(quote.ask_price)
            if 0 < bid < ask and abs((bid + ask) / 2 / close - 1) < 0.01:
                return fees + ask - bid
        self.counts["spread_unread"] += 1
        return fees

    def _rest(self, why: str, side: int, detail: str) -> None:
        self.counts[why] += 1
        self.log.info(f"rest {why} {side:+d} {self.config.instrument_id}: {detail}")
        refusal(self, rule=RULE, why=why, side=side, detail=detail)

    def book(self) -> Halt:
        cfg = self.config
        return Halt.restore(
            self.cache.get(KEY), day_loss_r=cfg.halt_day_loss_r, drawdown_r=cfg.halt_drawdown_r,
            losers=cfg.halt_losers, rejects=cfg.halt_rejects,
        )  # fmt: skip

    def floating(self) -> float:
        """Open P&L of every desk of this rule, marked at the last trade, else the mid."""
        total = 0.0
        for position in self.cache.positions_open():
            if rule_of_id(position.strategy_id) != RULE:
                continue
            price = self.cache.price(position.instrument_id, PriceType.LAST) or self.cache.price(
                position.instrument_id, PriceType.MID
            )
            if price is not None:
                total += position.unrealized_pnl(price).as_double()
        return total

    def interval(self) -> str:
        minutes = int(self.config.bar_type.spec.timedelta.total_seconds() // 60)
        return (
            f"{minutes // 1440}d"
            if minutes % 1440 == 0
            else (f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m")
        )

    def _plan_key(self) -> str:
        return f"{RULE}:plan:{self.id}"

    def _adopt(self) -> None:
        """A position a restart left open with no working stop gets its stop and target again."""
        iid = self.config.instrument_id
        raw = self.cache.get(self._plan_key())
        for position in self.cache.positions_open(instrument_id=iid, strategy_id=self.id):
            working = [
                o
                for o in self.cache.orders_open(instrument_id=iid, strategy_id=self.id)
                if o.is_reduce_only
            ]
            if any(o.order_type == OrderType.STOP_MARKET for o in working) or not raw:
                continue
            side, stop, target = json.loads(raw)
            qty = exit_quantity(self, position)
            if qty is None:
                continue
            closing = OrderSide.SELL if side > 0 else OrderSide.BUY
            local = emulation(self, iid)
            for order in (
                self.order_factory.stop_market(
                    iid, closing, qty, trigger_price=self.instrument.make_price(stop),
                    time_in_force=TimeInForce.GTC, reduce_only=True, **local,
                ),
                self.order_factory.limit(
                    iid, closing, qty, price=self.instrument.make_price(target),
                    time_in_force=TimeInForce.GTC, reduce_only=True, **local,
                ),
            ):  # fmt: skip
                self.submit_order(order, position_id=position.id)
            self.log.info(f"adopted {position.id}: stop {stop:g}, target {target:g}")

    def on_position_opened(self, event: PositionOpened) -> None:
        self.log.info(f"opened {event.position_id} at {event.avg_px_open}")

    def on_position_closed(self, event: PositionClosed) -> None:
        pnl = event.realized_pnl.as_double() if event.realized_pnl is not None else 0.0
        book = self.book()
        was = book.halted
        now = book.closed(pnl, self.clock.timestamp_ns() // (86_400 * 10**9), risk_money(self))
        self.cache.add(KEY, book.state())
        if now and not was:
            self.log.warning(f"{RULE} book halted: {now}; reset by deleting {KEY} from the cache")
            refusal(self, rule=RULE, why="book_halt", detail=now)
        self._cancel_exits()
        sig.publish(
            self,
            close_signal(
                self.instrument,
                self.interval(),
                float(event.avg_px_open),
                float(event.avg_px_close),
                event.entry == OrderSide.BUY,
            ),
        )

    def _cancel_exits(self) -> None:
        iid = self.config.instrument_id
        for order in self.cache.orders_open(instrument_id=iid, strategy_id=self.id):
            if order.is_reduce_only and not order.is_pending_cancel:
                self.cancel_order(order)

    def _refused(self, event: Any) -> None:
        self.counts["refused"] += 1
        refusal(self, rule=RULE, why=f"order refused: {event.reason}")
        book = self.book()
        was = book.halted
        now = book.refused(self.clock.timestamp_ns() // (86_400 * 10**9))
        self.cache.add(KEY, book.state())
        if now and not was:
            self.log.warning(f"{RULE} book halted: {now}; reset by deleting {KEY} from the cache")

    def on_order_rejected(self, event: OrderRejected) -> None:
        self._refused(event)

    def on_order_denied(self, event: OrderDenied) -> None:
        self._refused(event)

    def on_stop(self) -> None:
        """A deploy is a stop: cancel waiting entries, leave positions to their stop and target."""
        stand_down(self, self.config.instrument_id)

    def on_reset(self) -> None:
        self.detector.reset()
        self.counts = dict.fromkeys(COUNTS, 0)


def where(instrument: Any) -> str:
    kind = "spot" if isinstance(instrument, CurrencyPair) else "perp"
    return f"{instrument.id.venue.value.title()} {kind}"


def pair(instrument: Any) -> str:
    try:
        return sig.pair(instrument)
    except AttributeError:
        return instrument.id.symbol.value


def entry_signal(
    instrument: Any, interval: str, side: int, close: float, stop: float, target: float
) -> dict[str, Any]:
    """The entry at the bar's close, its stop and its target, each with its distance."""
    head = f"{'🟢 BUY' if side > 0 else '🔴 SELL'} · {pair(instrument)}  ({where(instrument)})"
    stop_side = "below" if side > 0 else "above"
    return topics.signal(
        strategy="H&S",
        head=head,
        instrument=str(instrument.id),
        setup=f"{interval} · neckline break",
        rows=[
            ("Entry", f"{sig.price(instrument, close)}   (market, at the {interval} close)"),
            (
                "Stop",
                f"{sig.price(instrument, stop)}   ({abs(stop / close - 1):.1%} {stop_side} entry)",
            ),
            ("Target", f"{sig.price(instrument, target)}   ({sig.pct(target / close - 1, 1)})"),
        ],
    )


def close_signal(
    instrument: Any, interval: str, entry: float, exit_: float, long: bool
) -> dict[str, Any]:
    """The move from entry to exit in the trade's direction, before fees."""
    move = (exit_ / entry - 1) * (1 if long else -1) if entry > 0 else 0.0
    return topics.signal(
        close=True,
        strategy="H&S",
        head=f"{'✅' if move >= 0 else '🔻'} CLOSED · {pair(instrument)}  ({where(instrument)})",
        instrument=str(instrument.id),
        setup=interval,
        rows=[
            ("Entry", sig.price(instrument, entry)),
            ("Exit", sig.price(instrument, exit_)),
            ("Result", f"{sig.pct(move, 1)} before fees"),
        ],
    )
