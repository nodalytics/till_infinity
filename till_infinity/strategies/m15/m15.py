"""`m15`: fade a 1h stochastic extreme on FX and gold, at the channel's fixed pip geometry.

Of 58 parity candidates this one matched the most signals beyond its random-time null
(recall z +6.0) and its side agrees with the posted side 71% against 53% at random times.
It reproduces the channel's timing on 0.15% of its fires, so it is not the channel's rule.
No edge has been measured for it.
"""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType, QuoteTick
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import PositionClosed
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from ...risk.m15.halt import FLATTEN, Halt, Limits, in_book
from .._exit import stand_down, submit_protected
from .._record import decision, guarded, refusal
from .._sizing import quantity_for
from .._spot import close
from . import _signal

RULE = "m15"
#: Shared by every desk of the family, so one halt binds the whole book.
HALT_KEY = "m15.halt"

COUNTS: tuple[str, ...] = (
    "bars",
    "cold",
    "fires",
    "halted",
    "stale",
    "off_session",
    "wide_spread",
    "day_cap",
    "held",
    "unpriced",
    "unsized",
    "entries",
    "flattened",
)


class M15Config(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    #: Closed 1-hour bars; the parity was measured on UTC hour boundaries.
    bar_type: BarType
    trade_size: Decimal = Decimal(0)
    risk: float = 0.0025
    allocation: float = 1.0
    k_period: int = 14
    upper: float = 80.0
    lower: float = 20.0
    #: The channel's distances in its own pips (`_signal.pip`): SL 150, TP3 100.
    stop_pips: float = 150.0
    target_pips: float = 100.0
    #: UTC hours entries may start in, [start, end), Monday to Friday: 89% of the
    #: channel's 906 posts fall in 07-21.
    session_start: int = 7
    session_end: int = 21
    #: Refuse when the quoted spread exceeds this many pips; 3 is 2% of the 150-pip stop.
    max_spread_pips: float = 3.0
    #: Entries per instrument per UTC day. The channel posted 1 a day on 827 of 866 days.
    entries_per_day: int = 1
    #: The book's kill switch, `risk/m15/halt.Limits`; `capital` in the account currency.
    capital: float = 1_000.0
    day_loss: float = 0.02
    drawdown: float = 0.06
    losers: int = 5
    stale_s: int = 7_200


class M15(Strategy):
    def __init__(self, config: M15Config) -> None:
        super().__init__(config)
        if not 0.0 <= config.lower < config.upper <= 100.0:
            raise ValueError(f"need 0 <= lower < upper <= 100, got {config.lower}, {config.upper}")
        self.instrument: Any = None
        self.window: deque[tuple[float, float, float]] = deque(maxlen=config.k_period)
        self.before = 0
        self.counts: dict[str, int] = dict.fromkeys(COUNTS, 0)
        self.day = -1
        self.today = 0
        self.halt = Halt(
            Limits(
                capital=config.capital,
                day_loss=config.day_loss,
                drawdown=config.drawdown,
                losers=config.losers,
                stale_s=config.stale_s,
            )
        )

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        self.halt.restore(self.cache.get(HALT_KEY))
        self.subscribe_quote_ticks(self.config.instrument_id)
        self.subscribe_bars(self.config.bar_type)

    # ---------------------------------------------------------------- the book

    def to_account(self, money: Any) -> float | None:
        """`money` in the account currency; None when no rate converts it."""
        venue = self.config.instrument_id.venue
        account = self.portfolio.account(venue)
        base = getattr(account, "base_currency", None) if account is not None else None
        if base is None or money.currency == base:
            return money.as_double()
        rate = self.cache.get_xrate(venue, money.currency, base)
        return None if rate is None else money.as_double() * rate

    def book_pnl(self) -> tuple[float, float] | None:
        """`(realised, floating)` for the family in the account currency; None when an open
        position has no quote of its own or a currency cannot be converted. Realised is the
        halt's sum of close events; floating marks each open position at its own mid."""
        floating = 0.0
        for position in self.cache.positions_open():
            if not in_book(position.strategy_id.value):
                continue
            quote = self.cache.quote_tick(position.instrument_id)
            if quote is None:
                return None
            mid = (quote.bid_price.as_double() + quote.ask_price.as_double()) / 2
            price = self.cache.instrument(position.instrument_id).make_price(mid)
            for money in (position.unrealized_pnl(price), position.realized_pnl):
                if money is None:
                    continue
                value = self.to_account(money)
                if value is None:
                    return None
                floating += value
        return self.halt.realised, floating

    def holding(self) -> int:
        """Open positions plus working entries on this desk's instrument: an entry not yet
        filled is already a bet."""
        cfg = self.config
        held = self.cache.positions_open(instrument_id=cfg.instrument_id, strategy_id=self.id)
        working = [
            o
            for o in self.cache.orders_open(instrument_id=cfg.instrument_id, strategy_id=self.id)
            if not o.is_reduce_only
        ]
        return len(held) + len(working)

    # ---------------------------------------------------------------- decisions

    @guarded
    def on_bar(self, bar: Bar) -> None:
        if bar.bar_type != self.config.bar_type:
            return
        self.counts["bars"] += 1
        self.window.append((bar.high.as_double(), bar.low.as_double(), bar.close.as_double()))
        if len(self.window) < self.config.k_period:
            self.counts["cold"] += 1
            return
        high, low, close_ = zip(*self.window, strict=True)
        k = _signal.percent_k(high, low, close_)
        now = _signal.state(k, self.config.upper, self.config.lower)
        side = _signal.entry(self.before, now)
        self.before = now
        if self._book_halted(bar.ts_event // 1_000_000_000):
            return
        if side:
            self.counts["fires"] += 1
            self._consider(side, k, bar)

    def _book_halted(self, now_s: int) -> bool:
        self.halt.restore(self.cache.get(HALT_KEY))
        pnl = self.book_pnl()
        if pnl is None:
            self.counts["unpriced"] += 1
            self.log.warning(f"{RULE}: the book cannot be priced; standing aside")
            return True
        action, why = self.halt.check(now_s, *pnl)
        self.cache.add(HALT_KEY, self.halt.state())
        if not action:
            return False
        self.counts["halted"] += 1
        if action == FLATTEN:
            for position in self.cache.positions_open(strategy_id=self.id):
                self.counts["flattened"] += 1
                close(self, position, tags=[f"rule={RULE}", f"why=halt: {why}"])
        self.log.warning(f"{RULE} halted ({action}): {why}")
        return True

    def _consider(self, side: int, k: float, bar: Bar) -> None:
        """The stand-asides in order; the first that binds is logged with its value."""
        cfg = self.config
        now_s = bar.ts_event // 1_000_000_000
        when = datetime.fromtimestamp(now_s, UTC)
        if stale := self.halt.stale(self.clock.timestamp_ns() // 1_000_000_000, now_s):
            return self._decline("stale", side, stale)
        if when.weekday() >= 5 or not cfg.session_start <= when.hour < cfg.session_end:
            return self._decline("off_session", side, f"{when:%a %H}h UTC")
        quote: QuoteTick | None = self.cache.quote_tick(cfg.instrument_id)
        pip = _signal.pip(cfg.instrument_id.symbol.value)
        if quote is None:
            return self._decline("wide_spread", side, "no quote")
        spread = (quote.ask_price.as_double() - quote.bid_price.as_double()) / pip
        if spread > cfg.max_spread_pips:
            return self._decline("wide_spread", side, f"spread {spread:.1f} pips")
        day = now_s // 86_400
        if day != self.day:
            self.day, self.today = day, 0
        if self.today >= cfg.entries_per_day:
            return self._decline("day_cap", side, f"{self.today} entries today")
        if held := self.holding():
            return self._decline("held", side, f"{held} positions or entries working")
        price = quote.ask_price.as_double() if side > 0 else quote.bid_price.as_double()
        self._enter(side, k, price, pip)
        return None

    def _decline(self, key: str, side: int, why: str) -> None:
        self.counts[key] += 1
        self.log.info(f"{RULE} {side:+d} declined: {key} ({why})")
        refusal(self, rule=RULE, why=key, side=side, value=why)

    def _enter(self, side: int, k: float, price: float, pip: float) -> None:
        cfg = self.config
        stop, target = _signal.bracket(side, price, pip, cfg.stop_pips, cfg.target_pips)
        distance = abs(price - stop)
        qty = quantity_for(self, distance, price)
        if qty is None:
            return self._decline("unsized", side, f"no size for a {cfg.stop_pips:g}-pip stop")
        entry = self.order_factory.market(
            instrument_id=cfg.instrument_id,
            order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
            quantity=qty,
            tags=decision(self, rule=RULE, side=side, stop_distance=distance, k=k, price=price),
        )
        if (
            submit_protected(self, entry=entry, side=side, qty=qty, stop=stop, target=target)
            is None
        ):
            return None
        self.counts["entries"] += 1
        self.today += 1
        self.log.info(f"{RULE} {side:+d} %K {k:.1f} qty {qty} stop {stop} target {target}")
        return None

    # ------------------------------------------------------------------ events

    def on_position_closed(self, event: PositionClosed) -> None:
        self.halt.restore(self.cache.get(HALT_KEY))
        pnl = self.to_account(event.realized_pnl)
        if pnl is None:
            self.halt.unpriced(f"close of {event.position_id} in {event.realized_pnl.currency}")
        else:
            self.halt.closed(f"{event.position_id.value}@{event.ts_closed}", pnl)
        self.cache.add(HALT_KEY, self.halt.state())

    def on_stop(self) -> None:
        self.log.info(f"{RULE} counts {self.counts}")
        stand_down(self, self.config.instrument_id)

    def on_reset(self) -> None:
        self.window.clear()
        self.before = 0
        self.counts = dict.fromkeys(COUNTS, 0)
        self.day, self.today = -1, 0
