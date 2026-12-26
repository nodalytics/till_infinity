# -------------------------------------------------------------------------------------------------
#  Copyright (C) 2015-2026 Nautech Systems Pty Ltd. All rights reserved.
#  https://nautechsystems.io
#
#  Licensed under the GNU Lesser General Public License Version 3.0 (the "License");
#  You may not use this file except in compliance with the License.
#  You may obtain a copy of the License at https://www.gnu.org/licenses/lgpl-3.0.en.html
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
# -------------------------------------------------------------------------------------------------
"""Take the thin side of a lopsided top of book: a modified `nautilus_trader` example.

Modified from `nautilus_trader/examples/strategies/orderbook_imbalance.py`. Long only on spot,
both sides on a linear perp, sized from a stop and held at most `hold_seconds`. The measurement:
`quant-research` `research/docs/book-imbalance.md`.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pandas as pd
from nautilus_trader.config import NonNegativeFloat, PositiveFloat, StrategyConfig
from nautilus_trader.model.data import OrderBookDeltas
from nautilus_trader.model.enums import BookType, OrderSide, OrderType, TimeInForce
from nautilus_trader.model.events import (
    OrderCanceled,
    OrderDenied,
    OrderExpired,
    OrderRejected,
    PositionChanged,
    PositionClosed,
    PositionOpened,
)
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from ...risk.overlap import holder
from .._booking import refused
from .._exit import abandon, out_of_universe, stand_down
from .._record import decision, guarded, refusal
from .._sizing import quantity_for, settled_equity
from .._spot import close, emulation, exit_quantity, short_refused, spot, trigger
from ..mm._quoting import depth
from . import _nfi

RULE = "orderbook_imbalance"
NS = 1_000_000_000
RETRY_SECONDS = 1.0
RETRY_MAX_SECONDS = 60.0


def retry_wait(failures: int) -> float:
    """Seconds before close number `failures + 1`: 1, 2, 4 ... and `RETRY_MAX_SECONDS` on."""
    return min(RETRY_SECONDS * 2 ** min(max(failures - 1, 0), 6), RETRY_MAX_SECONDS)


#: Most of allocated equity one entry off spot may hold as notional; the spot rules' 10%,
#: assumed, not measured. `TRADING_PERP_MAX_ENTRY_SHARE` overrides it.
PERP_ENTRY_SHARE = 0.10


def perp_entry_share() -> float:
    """`TRADING_PERP_MAX_ENTRY_SHARE` in (0, 1], else `PERP_ENTRY_SHARE`."""
    raw = (os.environ.get("TRADING_PERP_MAX_ENTRY_SHARE") or "").strip()
    try:
        share = float(raw) if raw else PERP_ENTRY_SHARE
    except ValueError:
        return PERP_ENTRY_SHARE
    return share if 0.0 < share <= 1.0 else PERP_ENTRY_SHARE


COUNTS: tuple[str, ...] = (
    "books",
    "triggers",
    "resting",
    "cooling",
    "unsized",
    "declined",
    "entries",
    "killed",
    "timeouts",
    "opposite",
    "adopted",
    "retries",
)


class OrderBookImbalanceConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    trade_size: Decimal = Decimal(0)
    allocation: float = 1.0
    #: Fraction of allocated equity lost if the stop fills at its trigger.
    risk: float = 0.01
    max_risk_money: NonNegativeFloat = 0.0
    #: Smaller over larger touch size under which the larger side is heavy.
    trigger_imbalance_ratio: PositiveFloat = 0.20
    #: The heavy side's size at its price, in quote currency; 0 admits any.
    trigger_min_notional: NonNegativeFloat = 0.0
    #: Seconds from one entry to the next. Every exit measured loses 10-20 bp a trade net and
    #: the trigger fires 100-600 times an hour a coin, so this caps the rate at which it loses.
    min_seconds_between_triggers: NonNegativeFloat = 60.0
    #: The time stop, in seconds from the fill. With the opposite exit it is the cap.
    hold_seconds: PositiveFloat = 300.0
    #: The protective stop, in basis points of the fill.
    stop_bps: PositiveFloat = 30.0
    #: Leave when the mirrored trigger is on: the least costly exit of the eight measured.
    exit_on_opposite: bool = True
    #: Off spot, every open position's notional on the venue together, entry included, as a
    #: multiple of allocated equity. Each entry is held further to `perp_entry_share()`.
    max_leverage: PositiveFloat = 1.0
    #: Off spot, rest the stop at the venue rather than in this node. Off by default: the
    #: Bybit demo's order lookup does not parse, so a venue stop is never acknowledged here
    #: and outlives its position there.
    stop_on_venue: bool = False
    #: A book whose last update is older than this is absent; 0 never ages one out.
    max_book_age_ms: NonNegativeFloat = 0.0


@dataclass(frozen=True, slots=True)
class Top:
    """One venue's best levels. Sizes in base units; `ts_ns` is the book's last update."""

    bid: float
    ask: float
    bid_size: float
    ask_size: float
    ts_ns: int = 0


def mirrored(top: Top) -> Top:
    """The book of the negated price: bids become asks. A short is a long on this."""
    return Top(-top.ask, -top.bid, top.ask_size, top.bid_size, top.ts_ns)


def bids_heavy(top: Top, ratio: float, min_notional: float) -> bool:
    if top.bid_size <= 0.0 or top.ask_size <= 0.0 or top.ask <= top.bid:
        return False
    return top.ask_size / top.bid_size < ratio and top.bid_size * abs(top.bid) >= min_notional


def signal(books: Mapping[str, Top], ratio: float, min_notional: float) -> int:
    """+1 when every book's bids are heavy, -1 when every book's asks are, else 0."""
    if not books:
        return 0
    if all(bids_heavy(t, ratio, min_notional) for t in books.values()):
        return 1
    if all(bids_heavy(mirrored(t), ratio, min_notional) for t in books.values()):
        return -1
    return 0


def fresh(books: Mapping[str, Top], now_ns: int, max_age_ns: int) -> dict[str, Top]:
    """The books young enough to read; every one when `max_age_ns` is 0."""
    if max_age_ns <= 0:
        return dict(books)
    return {k: t for k, t in books.items() if now_ns - t.ts_ns <= max_age_ns}


def rest(books: Mapping[str, Top], needed: tuple[str, ...]) -> bool:
    """Take no entry while a book the signal needs is absent."""
    return not needed or any(name not in books for name in needed)


def leave(books: Mapping[str, Top], side: int, ratio: float, min_notional: float) -> bool:
    """The held side's opposite signal is on."""
    return side != 0 and signal(books, ratio, min_notional) == -side


@dataclass
class Held:
    side: int = 0
    position_id: Any = None
    entry_id: Any = None
    stop_id: Any = None
    leaving: str = ""
    #: Books on which a held position had no stop placed, because nothing was sellable yet.
    unprotected: int = 0
    #: Closes of the held position that failed, which set the wait before the next.
    failures: int = 0
    #: No close of the held position is sent before this, in ns.
    retry_at: int = 0


class OrderBookImbalance(Strategy):
    def __init__(self, config: OrderBookImbalanceConfig) -> None:
        if not 0.0 < config.trigger_imbalance_ratio < 1.0:
            raise ValueError(f"trigger_imbalance_ratio must be in (0, 1): {config}")
        super().__init__(config)
        self.instrument = None
        self.held = Held()
        self.last_signal = 0
        self.last_trigger_ns = 0
        self.counts: dict[str, int] = dict.fromkeys(COUNTS, 0)

    def on_start(self) -> None:
        cfg = self.config
        self.instrument = self.cache.instrument(cfg.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {cfg.instrument_id}")
            self.stop()
            return
        self.subscribe_order_book_deltas(
            instrument_id=cfg.instrument_id,
            book_type=BookType.L2_MBP,
            depth=depth(cfg.instrument_id, 1),
        )
        self.adopt()

    def books(self) -> dict[str, Top]:
        """The traded venue's top, from the book the data engine keeps in the cache."""
        book = self.cache.order_book(self.config.instrument_id)
        if book is None:
            return {}
        bid, ask = book.best_bid_price(), book.best_ask_price()
        bid_size, ask_size = book.best_bid_size(), book.best_ask_size()
        if bid is None or ask is None or bid_size is None or ask_size is None:
            return {}
        top = Top(float(bid), float(ask), float(bid_size), float(ask_size), int(book.ts_last))
        return {self.config.instrument_id.venue.value: top}

    @guarded
    def on_order_book_deltas(self, deltas: OrderBookDeltas) -> None:
        cfg = self.config
        if deltas.instrument_id != cfg.instrument_id:
            return
        self.counts["books"] += 1
        now = self.clock.timestamp_ns()
        books = fresh(self.books(), now, int(cfg.max_book_age_ms * 1_000_000))
        ratio, floor = cfg.trigger_imbalance_ratio, cfg.trigger_min_notional
        sig = signal(books, ratio, floor)
        changed, self.last_signal = sig != self.last_signal, sig
        position = self._position()
        if position is not None:
            if not self.held.leaving and self._bare():
                self._protect(position, self.held.side, float(position.avg_px_open))
            opposite = cfg.exit_on_opposite and leave(books, self.held.side, ratio, floor)
            if opposite and not self.held.leaving and now >= self.held.retry_at:
                self.counts["opposite"] += 1
                self._flatten(position, "opposite")
            return
        if not changed or sig == 0:
            return
        self.counts["triggers"] += 1
        venue = cfg.instrument_id.venue.value
        if rest(books, (venue,)):
            self.counts["resting"] += 1
            return
        if now - self.last_trigger_ns < cfg.min_seconds_between_triggers * NS:
            self.counts["cooling"] += 1
            return
        if self._entering():
            return
        self.last_trigger_ns = now
        self._enter(sig, books[venue])

    def _enter(self, side: int, top: Top) -> None:
        cfg = self.config
        iid = cfg.instrument_id
        if out_of_universe(self, RULE, side) or short_refused(self, iid, side, RULE):
            return
        owner = holder(self.cache, iid, side)
        if owner is not None:
            self.counts["declined"] += 1
            refusal(self, rule=RULE, why="held_elsewhere", side=side, holder=owner)
            return
        price = top.ask if side > 0 else top.bid
        distance = price * cfg.stop_bps / 1e4
        qty = quantity_for(self, distance, price=price)
        qty = self._capped(qty, price, top.ask_size if side > 0 else top.bid_size)
        if qty is None:
            self.counts["unsized"] += 1
            refusal(self, rule=RULE, why="unsized", side=side, stop=distance)
            return
        if refused(self, iid, side):
            self.counts["declined"] += 1
            return
        tags = decision(
            self,
            rule=RULE,
            side=side,
            stop_distance=distance,
            reason="bids_heavy" if side > 0 else "asks_heavy",
            bid_size=top.bid_size,
            ask_size=top.ask_size,
        )
        # Fill-or-kill at the touch that was read: a touch that moved is not the trade measured.
        order = self.order_factory.limit(
            instrument_id=iid,
            order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
            quantity=qty,
            price=self.instrument.make_price(price),
            time_in_force=TimeInForce.FOK,
            tags=tags,
        )
        self.held = Held(side=side, entry_id=order.client_order_id)
        self.counts["entries"] += 1
        self.submit_order(order)

    def _capped(self, qty: Any, price: float, touch: float) -> Any:
        """`qty` no larger than the touch it takes; off spot, no more notional than the entry
        share, nor than what `max_leverage` leaves after every position open on the venue."""
        if qty is None:
            return None
        want = min(qty.as_double(), touch)
        venue = self.config.instrument_id.venue
        if not spot(self, self.config.instrument_id):
            equity = self.config.allocation * settled_equity(self, self.instrument)
            held = sum(
                p.quantity.as_double() * float(p.avg_px_open) * float(p.multiplier)
                for p in self.cache.positions_open(venue=venue)
            )
            room = min(perp_entry_share() * equity, self.config.max_leverage * equity - held)
            want = min(want, max(room, 0.0) / price)
        if want < self.instrument.size_increment.as_double():
            return None
        capped = self.instrument.make_qty(want, round_down=True)
        floor = self.instrument.min_quantity
        if capped.as_double() <= 0.0 or (floor is not None and capped < floor):
            return None
        return capped

    def _entering(self) -> bool:
        order = self.cache.order(self.held.entry_id) if self.held.entry_id is not None else None
        return order is not None and not order.is_closed

    def _position(self) -> Any:
        pid = self.held.position_id
        position = self.cache.position(pid) if pid is not None else None
        return position if position is not None and position.is_open else None

    def _protect(self, position: Any, side: int, entry: float) -> None:
        """Rest the stop `stop_bps` beyond `entry`; on spot this node holds it."""
        qty = exit_quantity(self, position)
        if qty is None:
            # On spot the coin can reach the wallet after the fill does; the next book retries.
            if not self.held.unprotected:
                self.log.warning(f"no stop for {position.id} yet: nothing sellable")
            self.held.unprotected += 1
            return
        trigger = entry * (1 - side * self.config.stop_bps / 1e4)
        order = self.order_factory.stop_market(
            instrument_id=position.instrument_id,
            order_side=OrderSide.SELL if side > 0 else OrderSide.BUY,
            quantity=qty,
            trigger_price=self.instrument.make_price(trigger),
            time_in_force=TimeInForce.GTC,
            reduce_only=True,
            **self._held_by(position.instrument_id),
        )
        self.held.stop_id = order.client_order_id
        self.submit_order(order, position_id=position.id)

    def _held_by(self, instrument_id: Any) -> dict[str, Any]:
        """This node holds the stop on spot always, and off spot unless `stop_on_venue`."""
        if self.config.stop_on_venue or spot(self, instrument_id):
            return emulation(self, instrument_id)
        return {"emulation_trigger": trigger(instrument_id)}

    def _bare(self) -> bool:
        stop = self.cache.order(self.held.stop_id) if self.held.stop_id is not None else None
        return stop is None or stop.is_closed

    def _due(self, position: Any) -> None:
        due = position.ts_opened + int(self.config.hold_seconds * NS)
        now = self.clock.timestamp_ns()
        self.clock.set_time_alert(
            self._timer(position.id),
            pd.Timestamp(max(due, now + NS // 10), tz="UTC"),
            self._held_too_long,
            override=True,
        )

    def adopt(self) -> None:
        """Take back what a restart left: the position, its stop or a new one, and its time
        stop counted from when it opened."""
        iid = self.config.instrument_id
        for position in self.cache.positions_open(instrument_id=iid, strategy_id=self.id):
            side = 1 if position.is_long else -1
            self.held = Held(side=side, position_id=position.id)
            stops = self._stops()
            if stops:
                self.held.stop_id = stops[-1].client_order_id
                self._clear_stops(keep=self.held.stop_id)
            else:
                self._protect(position, side, float(position.avg_px_open))
            self._due(position)
            self.counts["adopted"] += 1
            self.log.info(f"{RULE} adopted {position.id}, stop {self.held.stop_id}")
            return

    def _flatten(self, position: Any, why: str) -> None:
        """Close at market and leave the stop working until the position is closed: the stop is
        reduce-only and, on spot, held by this node, so it locks no coin. A close that fails
        is retried after `RETRY_SECONDS`."""
        self.held.leaving = why
        if not close(self, position, tags=[f"rule={RULE}", f"why={why}"]):
            self._retry(position, "nothing sellable")
            return
        self.log.info(f"{RULE} closing {position.id}: {why}")

    def _retry(self, position: Any, reason: str) -> None:
        """Retry after 1 s, doubling to `RETRY_MAX_SECONDS`: a position this cache holds and
        the venue does not - closed by hand, say - is refused every time."""
        self.counts["retries"] += 1
        self.held.failures += 1
        self.held.leaving = ""
        stop = self.cache.order(self.held.stop_id) if self.held.stop_id is not None else None
        if stop is None or stop.is_closed:
            self._protect(position, self.held.side, float(position.avg_px_open))
        wait = retry_wait(self.held.failures)
        self.held.retry_at = self.clock.timestamp_ns() + int(wait * NS)
        self.log.warning(f"{RULE} close of {position.id} failed ({reason}); retry in {wait:g}s")
        self.clock.set_time_alert(
            self._timer(position.id),
            pd.Timestamp(self.held.retry_at, tz="UTC"),
            self._held_too_long,
            override=True,
        )

    def _closing(self, event: Any) -> bool:
        """Whether `event` is about this desk's market close of the held position."""
        order = self.cache.order(event.client_order_id)
        return (
            order is not None
            and self.held.leaving != ""
            and order.order_type == OrderType.MARKET
            and order.is_reduce_only
        )

    def _timer(self, position_id: Any) -> str:
        return f"{RULE}-hold-{position_id}"

    @guarded
    def _held_too_long(self, event: Any) -> None:
        position = self._position()
        if position is None or event.name != self._timer(position.id) or self.held.leaving:
            return
        self.counts["timeouts"] += 1
        self._flatten(position, "time")

    def on_position_opened(self, event: PositionOpened) -> None:
        position = self.cache.position(event.position_id)
        if position is None:
            return
        self.held.position_id = event.position_id
        self.held.side = 1 if position.is_long else -1
        self._protect(position, self.held.side, float(event.avg_px_open))
        self._due(position)

    def on_position_changed(self, event: PositionChanged) -> None:
        _nfi.changed(self, event)
        position = self._position()
        if position is None or not self.held.leaving:
            return
        orders = self.cache.orders(instrument_id=self.config.instrument_id, strategy_id=self.id)
        closing = [o for o in orders if o.is_reduce_only and o.order_type == OrderType.MARKET]
        if not any(not o.is_closed for o in closing):
            self._retry(position, f"{position.quantity} left after the close filled")

    def on_position_closed(self, event: PositionClosed) -> None:
        name = self._timer(event.position_id)
        if name in self.clock.timer_names:
            self.clock.cancel_timer(name)
        if event.position_id != self.held.position_id:
            return
        cancelled = self._clear_stops()
        self.log.info(
            f"{RULE} closed {event.position_id}: {self.held.leaving or 'stop'}, "
            f"{cancelled} stops cancelled"
        )
        self.held = Held()

    def _stops(self) -> list[Any]:
        """This desk's stops not yet closed, newest last. Not only the working ones: a stop the
        venue holds can sit SUBMITTED here when its acknowledgement never parsed."""
        orders = self.cache.orders(instrument_id=self.config.instrument_id, strategy_id=self.id)
        live = [o for o in orders if o.is_reduce_only and o.order_type == OrderType.STOP_MARKET]
        return sorted((o for o in live if not o.is_closed), key=lambda o: o.ts_init)

    def _clear_stops(self, keep: Any = None) -> int:
        """Cancel every stop of this desk but `keep`, one by one: never a cancel-all, which
        on a venue that scopes it to the symbol would take other desks' orders too."""
        doomed = [o for o in self._stops() if o.client_order_id != keep and not o.is_pending_cancel]
        for order in doomed:
            self.cancel_order(order)
        return len(doomed)

    def _unfilled(self, event: Any) -> None:
        position = self._position()
        if position is not None and self._closing(event):
            self._retry(position, type(event).__name__)
            return
        if position is not None and event.client_order_id == self.held.stop_id:
            if not self.held.leaving:
                self.log.warning(f"{RULE} stop of {position.id} ended while held; replacing it")
                self._protect(position, self.held.side, float(position.avg_px_open))
            return
        if event.client_order_id != self.held.entry_id or self.held.position_id is not None:
            return
        self.counts["killed"] += 1
        abandon(self, event)
        self.held = Held()

    @guarded
    def on_order_canceled(self, event: OrderCanceled) -> None:
        self._unfilled(event)

    @guarded
    def on_order_expired(self, event: OrderExpired) -> None:
        self._unfilled(event)

    @guarded
    def on_order_rejected(self, event: OrderRejected) -> None:
        self._refused(event)

    @guarded
    def on_order_denied(self, event: OrderDenied) -> None:
        self._refused(event)

    def _refused(self, event: Any) -> None:
        """A refused entry is a decline; a refused stop leaves the position bare, so it closes."""
        refusal(self, rule=RULE, why=f"order refused: {event.reason}")
        if event.client_order_id == self.held.entry_id or self._closing(event):
            self._unfilled(event)
            return
        position = self._position()
        if position is not None and event.client_order_id == self.held.stop_id:
            self._flatten(position, f"stop refused: {event.reason}")

    def on_stop(self) -> None:
        """Positions and their stops stay; `adopt` takes them back on the next start."""
        self.log.info(f"{RULE} counts {self.counts}")
        stand_down(self, self.config.instrument_id)

    def on_reset(self) -> None:
        self.held = Held()
        self.last_signal = 0
        self.last_trigger_ns = 0
        self.counts = dict.fromkeys(COUNTS, 0)
