"""`coinsig`: enter on a close through the prior 72 closed hours' range, in the break's direction.

Off by default and in no book. Station: timing parity with the Coin Signals channel's futures
posts only; its own P&L is unmeasured. The stop and target default to the channel's median
geometry on those posts: the stop 7% away, the target 9% (its median second target).
"""

from __future__ import annotations

from collections import deque
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import OrderDenied, OrderRejected, PositionClosed
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from ...risk.coinsig.halt import TRIPS, BookHalt, Limits
from .._exit import held_side, submit_protected
from .._record import decision, guarded, refusal
from .._sizing import quantity_for
from . import _signal

RULE = "coinsig"
#: The book's halt is one record in the cache, shared by every `coinsig` desk.
HALT_KEY = "coinsig.halt"
COUNTS = ("bars", "breaks", "entries", "warming", "stale", "cost", "long_only", "held",
          "halted", "unsized", "flattened")  # fmt: skip


class CoinsigConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    #: Must be hourly: the lookback is in bars.
    bar_type: BarType
    trade_size: Decimal = Decimal(0)
    allocation: float = 1.0
    risk: float = 0.0
    lookback: int = _signal.LOOKBACK
    #: Fractions of the fill.
    stop: float = 0.07
    target: float = 0.09
    #: A short is sent only when this is set; `submit_protected` still refuses one on spot.
    allow_short: bool = False
    #: Stand aside when the round-trip fee is more than this share of the stop distance.
    fee: float = 0.001
    max_cost_share: float = 0.10
    #: Stand aside when the bar closed more than this many seconds before the clock.
    stale_s: float = 7_200.0
    #: The book's kill switch; see `risk/coinsig/halt.py`.
    capital: float = 500.0
    day_loss: float = 0.03
    drawdown: float = 0.15
    losers: int = 6
    rejects: int = 3
    exposure: float = 1.0


class Coinsig(Strategy):
    def __init__(self, config: CoinsigConfig) -> None:
        super().__init__(config)
        n = config.lookback + 1
        self.high: deque[float] = deque(maxlen=n)
        self.low: deque[float] = deque(maxlen=n)
        self.close: deque[float] = deque(maxlen=n)
        self.last = 0
        self.instrument = None
        self.counts = dict.fromkeys(COUNTS, 0)
        c = config
        self.limits = Limits(capital=c.capital, day_loss=c.day_loss, drawdown=c.drawdown,
                             losers=c.losers, rejects=c.rejects, exposure=c.exposure,
                             stale_s=c.stale_s)  # fmt: skip

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        self.subscribe_bars(self.config.bar_type)

    def halt(self) -> BookHalt:
        h = BookHalt(self.limits)
        h.restore(self.cache.get(HALT_KEY))
        return h

    def keep(self, h: BookHalt) -> None:
        self.cache.add(HALT_KEY, h.state())

    def book_marks(self, close: float) -> tuple[float, float, float]:
        """Realised, floating and open notional over every `coinsig` desk's positions only."""
        realised = floating = notional = 0.0
        for p in self.cache.positions():
            if not str(p.strategy_id).startswith(f"{type(self).__name__}-"):
                continue
            realised += float(p.realized_pnl or 0)
            if p.is_open:
                last = (
                    close if p.instrument_id == self.config.instrument_id else float(p.avg_px_open)
                )
                floating += float(p.unrealized_pnl(self.instrument.make_price(last)))
                notional += abs(float(p.quantity)) * last
        return realised, floating, notional

    def stand_aside(self, why: str, side: int, value: object) -> None:
        self.counts[why] += 1
        self.log.info(f"{RULE} {self.config.instrument_id} rests: {why} = {value}")
        refusal(self, rule=RULE, why=why, side=side)

    @guarded
    def on_bar(self, bar: Bar) -> None:
        self.counts["bars"] += 1
        close = float(bar.close)
        self.high.append(float(bar.high))
        self.low.append(float(bar.low))
        self.close.append(close)
        h = self.halt()
        realised, floating, notional = self.book_marks(close)
        now_ms = self.clock.timestamp_ns() // 1_000_000
        for name in h.on_equity(h.equity(realised, floating), now_ms, notional):
            action, reset = TRIPS[name]
            self.log.warning(
                f"{RULE} book halt {name}: {h.tripped[name]} - {action}, resets {reset}"
            )
        if h.must_flatten and self.cache.positions_open(strategy_id=self.id):
            self.counts["flattened"] += 1
            self.close_all_positions(self.config.instrument_id)
        self.keep(h)
        now = _signal.side(list(self.high), list(self.low), list(self.close), self.config.lookback)
        fresh = now not in (0, self.last)
        self.last = now
        if len(self.close) <= self.config.lookback:
            self.counts["warming"] += 1
            return
        if not fresh:
            return
        self.counts["breaks"] += 1
        self.decide(now, close, bar.ts_event // 1_000_000, now_ms, h)

    def decide(self, side: int, close: float, bar_ms: int, now_ms: int, h: BookHalt) -> None:
        cfg = self.config
        if side < 0 and not cfg.allow_short:
            return self.stand_aside("long_only", side, "allow_short=False")
        if h.stale(bar_ms, now_ms):
            return self.stand_aside("stale", side, f"{(now_ms - bar_ms) / 1000:.0f}s")
        cost = 2 * cfg.fee / cfg.stop
        if cost > cfg.max_cost_share:
            return self.stand_aside("cost", side, f"{cost:.3f} of the stop")
        if why := h.blocks_entry():
            return self.stand_aside("halted", side, why)
        if held_side(self, cfg.instrument_id, side) or self.cache.positions_open(
            strategy_id=self.id
        ):
            return self.stand_aside("held", side, "a position is open")
        stop = close * (1 - side * cfg.stop)
        target = close * (1 + side * cfg.target)
        qty = quantity_for(self, close * cfg.stop, price=close)
        if qty is None:
            return self.stand_aside("unsized", side, close * cfg.stop)
        tags = decision(
            self, rule=RULE, side=side, stop_distance=close * cfg.stop, reason="range_break"
        )
        entry = self.order_factory.market(
            cfg.instrument_id, OrderSide.BUY if side > 0 else OrderSide.SELL, qty, tags=tags
        )
        if (
            submit_protected(self, entry=entry, side=side, qty=qty, stop=stop, target=target)
            is not None
        ):
            self.counts["entries"] += 1
        return None

    def on_position_closed(self, event: PositionClosed) -> None:
        h = self.halt()
        for name in h.on_close(float(event.realized_pnl)):
            self.log.warning(f"{RULE} book halt {name}: {h.tripped[name]}")
        self.keep(h)

    def on_order_rejected(self, event: OrderRejected) -> None:
        h = self.halt()
        h.on_reject(str(event.reason))
        self.keep(h)

    def on_order_denied(self, event: OrderDenied) -> None:
        self.log.info(f"{RULE} order denied: {event.reason}")

    def on_reset(self) -> None:
        self.high.clear()
        self.low.clear()
        self.close.clear()
        self.last = 0
        self.counts = dict.fromkeys(COUNTS, 0)
