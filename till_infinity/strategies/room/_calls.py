"""A call - a coin, a buy zone `lo..hi`, a stop and a target - bought and managed on spot.

Shared by every source of calls the room family has, so a call from the
scanner and one followed from a person are bought, protected and closed the
same way. The zone is bought in legs, each a GTC limit; every fill moves one
stop and one target over everything held, both held by the node on spot.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from nautilus_trader.model.enums import OrderSide, TimeInForce
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId

from ...risk.overlap import cooling, holder
from ...risk.room.halt import Halt
from ...risk.room.watch import trip_alert
from ...risk.volstate import declined
from .. import _signal as sig
from .._book import capped
from .._exit import trailed
from .._record import decision, refusal
from .._sizing import Venue
from .._spot import emulation, holding, price_of, sellable

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
#: A refused sale is tried again after 1, 2, 4 ... minutes, this many times.
SALE_RETRIES = 6
#: A call under the venue's minimum is raised to it when that risks at most this many
#: times the call's own loss; above it the call is refused.
LIFT = 2.0


@dataclass(frozen=True, slots=True)
class Rules:
    """How a call is bought and managed. Prices are fractions, money is quote currency."""

    #: Legs as `(at, weight)`: `at` 0 is the zone top, 1 its bottom.
    split: tuple[tuple[float, float], ...] = ((0.0, 0.6), (0.5, 0.4))
    stop_below: float = 0.07
    #: Loss if every leg fills and the stop is hit, fees included; 0 uses `risk_fraction`.
    loss: float = 0.0
    #: With `loss` 0, that loss as a share of the rule's own equity.
    risk_fraction: float = 0.0102
    #: Round-trip fees and slippage, used only to size.
    cost: float = 0.003
    #: The most one call may buy, as a share of the rule's own equity.
    max_notional: float = 0.10
    #: Calls live at once; 0 is no limit.
    max_open: int = 0
    fill_hours: float = 24.0
    max_hold_days: float = 14.0
    trail_after: float = 0.15
    trail: float = 0.10
    #: The trail moves only when the new stop is this much above the old.
    trail_step: float = 0.003
    #: Share sold at `partial_at` over the average buy, once; 0 is off.
    partial: float = 0.5
    partial_at: float = 0.10
    capital: float = 500.0
    drawdown: float = 0.25
    #: Smallest sale worth sending, as the source's venue minimum plus margin.
    min_sale: float = 6.0


@dataclass(frozen=True, slots=True)
class Call:
    instrument_id: InstrumentId
    lo: float
    hi: float
    #: Take-profit as a fraction over the average buy.
    target: float
    source: str
    #: Share of a normal trade, 1 for full.
    size: float = 1.0
    #: The signal's hour (ms // 3,600,000): with the symbol, the key its notes join on.
    hour: int = 0


@dataclass(frozen=True, slots=True)
class Leg:
    price: float
    qty: float


def floor_to(x: float, step: float) -> float:
    places = max(0, -math.floor(math.log10(step))) if step < 1 else 0
    return round(math.floor(x / step + 1e-9) * step, places + 2)


def ceil_to(x: float, step: float) -> float:
    places = max(0, -math.floor(math.log10(step))) if step < 1 else 0
    return round(math.ceil(x / step - 1e-9) * step, places + 2)


def legs_of(call: Call, rules: Rules, tick: float) -> list[tuple[float, float]]:
    """`(price, weight)` per leg, top first, on the tick grid."""
    return [
        (round(round((call.hi - at * (call.hi - call.lo)) / tick) * tick, 12), w)
        for at, w in rules.split
    ]


def stop_of(call: Call, rules: Rules, tick: float) -> float:
    return floor_to(call.lo * (1 - rules.stop_below), tick)


def unit_loss(parts: list[tuple[float, float]], stop: float, cost: float) -> float:
    """Loss per unit of the leg multiplier: what one weighted unit loses at the stop."""
    return sum(w * (p - stop + cost * p) for p, w in parts)


def budget(parts: list[tuple[float, float]], stop: float, rules: Rules, size: float, eq: float):
    """The loss to size for, cut so the call's notional stays within its share of equity."""
    loss = (rules.loss if rules.loss > 0 else rules.risk_fraction * eq) * size
    k = loss / unit_loss(parts, stop, rules.cost)
    notional = sum(w * p for p, w in parts) * k
    cap = rules.max_notional * eq
    return loss * cap / notional if notional > cap else loss


@dataclass(slots=True)
class Trade:
    id: int
    instrument: str
    source: str
    lo: float
    hi: float
    stop: float
    first_stop: float
    target_pct: float
    added_ms: int
    status: str = "waiting"
    legs: list[str] = field(default_factory=list)
    working: list[str] = field(default_factory=list)
    stop_id: str = ""
    target_id: str = ""
    exits: list[str] = field(default_factory=list)
    opened_ms: int = 0
    filled: float = 0.0
    spent: float = 0.0
    held: float = 0.0
    cost: float = 0.0
    proceeds: float = 0.0
    entry: float = 0.0
    target: float = 0.0
    peak: float = 0.0
    trailing: bool = False
    partial_done: bool = False
    closing: str = ""
    risk: float = 0.0
    size: float = 1.0
    pnl: float = 0.0
    reason: str = ""
    closed_ms: int = 0
    #: A sale the venue refused, its reason, the attempts and when to try again.
    retry: str = ""
    retries: int = 0
    retry_ms: int = 0
    hour: int = 0
    #: Marked when the BTC filter turned off in profit; `break_even` once the stop moved.
    to_break_even: bool = False
    break_even: bool = False
    #: The share of its size the book's depth cap left the call, 0 when it did not bind.
    book_cap: float = 0.0
    #: A book hold keeps the trail from selling or rising until this time (ms).
    hold_ms: int = 0
    #: Its BUY card was built, so a later refusal or expiry is posted beside it.
    carded: bool = False

    @property
    def live(self) -> bool:
        return self.status in ("waiting", "open")


class Calls:
    """Buys calls and manages them on one strategy, which it reads but does not subclass."""

    def __init__(self, strategy: Any, rules: Rules, rule: str, *, sell_haircut: float) -> None:
        self.s = strategy
        self.rules = rules
        self.rule = rule
        #: Spot fees taken in the coin leave less than was bought to sell.
        self.haircut = sell_haircut
        self.trades: dict[str, Trade] = {}
        self.closed: list[Trade] = []
        self.realised = 0.0
        self.next_id = 1
        #: The BTC filter at its last read, kept across restarts; None before the first.
        self.market_on: bool | None = None
        self.halt = Halt(rules.capital, rules.drawdown)
        #: The rule's other long books, which share this one's caps and drawdown budget.
        self.elsewhere_live: Callable[[str | None], int] = lambda _source: 0
        self.elsewhere_pnl: Callable[[], float] = lambda: 0.0
        self._owner: dict[str, str] = {}
        #: Orders this rule asked to cancel: their cancellation is not a refusal.
        self._asked: set[str] = set()
        #: Called with each trade that closed after buying, once.
        self.on_closed: Callable[[Trade], None] | None = None
        #: `(trade, price)` after the partial is sold at its level; a book exit posts its own.
        self.on_partial: Callable[[Trade, float], None] | None = None
        #: `(trade, kind)`: `added` a later leg filled, `break_even` or `trailing` the stop rose,
        #: `refused` every leg was denied or rejected before any filled, `expired` none filled.
        self.on_news: Callable[[Trade, str], None] | None = None

    # ---- the record ----

    def state(self) -> bytes:
        return json.dumps(
            {
                "trades": [asdict(t) for t in self.trades.values()],
                "realised": self.realised,
                "next_id": self.next_id,
                "market_on": self.market_on,
                "halt": json.loads(self.halt.state()),
            }
        ).encode()

    def restore(self, raw: bytes | None) -> None:
        if not raw:
            return
        kept = json.loads(raw)
        self.realised = float(kept.get("realised") or 0.0)
        self.next_id = int(kept.get("next_id") or 1)
        self.market_on = kept.get("market_on")
        self.halt.restore(json.dumps(kept.get("halt") or {}).encode())
        for row in kept.get("trades") or ():
            trade = Trade(**row)
            self.trades[trade.instrument] = trade
            for oid in [*trade.legs, trade.stop_id, trade.target_id, *trade.exits]:
                if oid:
                    self._owner[oid] = trade.instrument

    def live(self, source: str | None = None) -> int:
        """Live calls here and, through `elsewhere_live`, on the rule's other long books."""
        return self.elsewhere_live(source) + sum(
            1
            for t in self.trades.values()
            if t.live and (source is None or t.source.startswith(source))
        )

    def now_ms(self) -> int:
        return self.s.clock.timestamp_ns() // 1_000_000

    def owns(self, client_order_id: Any) -> bool:
        return str(client_order_id) in self._owner

    # ---- entry ----

    def place(  # noqa: PLR0911 - one return per refusal
        self, call: Call, last: float, guard: Callable[[float], Any] | None = None
    ) -> str:
        """Buy `call`'s zone, or say why not. Empty on success. `guard` is the book's
        `Verdict` on the whole notional, which may cap the legs."""
        r = self.rules
        iid = call.instrument_id
        instrument = self.s.cache.instrument(iid)
        if self.halt.halted:
            return "halted"
        if instrument is None:
            return "no instrument"
        if str(iid) in self.trades:
            return "already managing it"
        if r.max_open > 0 and self.live() >= r.max_open:
            return f"{r.max_open} calls already live"
        held_by = holder(self.s.cache, iid, 1)
        if held_by is not None:
            return f"{held_by} already holds or is buying it"
        tick = float(instrument.price_increment)
        stop = stop_of(call, r, tick)
        now = self.s.clock.timestamp_ns()
        if why := declined(self.s.cache, iid, 1, self.rule, at_ns=now, stop=stop):
            return why
        if wait := cooling(self.s.cache, iid, 1, now, self.s.id):
            return wait
        if last <= stop:
            return f"price {last} is at or below the stop {stop}"
        if last >= ceil_to(call.hi * (1 + call.target), tick):
            return f"price {last} is past the target from the zone top"
        legs, why = self._plan(instrument, legs_of(call, r, tick), stop, call)
        if legs is None:
            return why
        legs, share, why = self._booked(instrument, legs, stop, guard)
        if legs is None:
            return why
        total = sum(leg.qty * leg.price for leg in legs)
        free = self._free(instrument)
        if free is not None and total * 1.01 > free:
            return f"not enough free {instrument.quote_currency} ({free:.2f}) for {total:.2f}"
        risk = sum(leg.qty * (leg.price - stop + r.cost * leg.price) for leg in legs)
        trade = Trade(
            id=self.next_id, instrument=str(iid), source=call.source, lo=call.lo, hi=call.hi,
            stop=stop, first_stop=stop, target_pct=call.target, added_ms=self.now_ms(),
            risk=risk, size=call.size, hour=call.hour, book_cap=round(share, 3),
        )  # fmt: skip
        self.next_id += 1
        tags = decision(
            self.s, rule=self.rule, side=1, stop_distance=legs[0].price - stop, source=call.source,
            lo=call.lo, hi=call.hi, target=call.target, size=call.size, risk=risk,
            hour=call.hour or None, **({"book_cap": round(share, 3)} if share else {}),
        )  # fmt: skip
        orders = [
            self.s.order_factory.limit(
                instrument_id=iid,
                order_side=OrderSide.BUY,
                quantity=instrument.make_qty(leg.qty),
                price=instrument.make_price(leg.price),
                time_in_force=TimeInForce.GTC,
                tags=tags,
            )
            for leg in legs
        ]
        for order in orders:
            oid = str(order.client_order_id)
            trade.legs.append(oid)
            trade.working.append(oid)
            self._owner[oid] = str(iid)
        # Written down before anything is sent, so a restart finds whatever fills.
        self.trades[str(iid)] = trade
        self.save()
        for order in orders:
            self.s.submit_order(order)
        self.s.log.info(
            f"{iid}: BUY {' + '.join(f'{leg.qty} @ {leg.price}' for leg in legs)} "
            f"(zone {call.lo}-{call.hi}), stop {stop}, target +{call.target:.0%}, "
            f"max loss {risk:.2f} [{call.source}]"
        )
        return ""

    def _free(self, instrument) -> float | None:
        account = self.s.portfolio.account(instrument.id.venue)
        money = account.balance_free(instrument.quote_currency) if account is not None else None
        return money.as_double() if money is not None else None

    def _sized(self, instrument, parts, stop: float, call: Call) -> list[Leg] | None:
        eq = self.equity()
        loss = budget(parts, stop, self.rules, call.size, eq)
        per = unit_loss(parts, stop, self.rules.cost)
        legs = []
        for price, weight in parts:
            qty = self.s.quantity(instrument, loss, per / weight, price)
            if qty is None:
                return None
            legs.append(Leg(price, float(qty)))
        return legs

    def _plan(self, instrument, parts, stop: float, call: Call) -> tuple[list[Leg] | None, str]:
        """The zone's legs; one leg where they are too small; one lifted to the minimum last."""
        legs = self._sized(instrument, parts, stop, call)
        if legs is None or any(self._too_small(instrument, leg, stop) for leg in legs):
            parts = [(parts[0][0], 1.0)]
            legs = self._sized(instrument, parts, stop, call)
        if legs is None or any(self._too_small(instrument, leg, stop) for leg in legs):
            return self._lifted(instrument, parts, stop, call)
        if self._unsellable(instrument, legs, stop):
            return self._lifted(instrument, [(parts[0][0], 1.0)], stop, call)
        return legs, ""

    def _lifted(self, instrument, parts, stop: float, call: Call) -> tuple[list[Leg] | None, str]:
        """One leg at the smallest size the venue takes and can sell back, when that risks at
        most `LIFT` times the call's own loss and stays inside its notional cap."""
        price = parts[0][0]
        step = float(instrument.size_increment)
        least = float(instrument.min_quantity) if instrument.min_quantity is not None else 0.0
        notional = instrument.min_notional
        floor = notional.as_double() if notional is not None else 0.0
        fee = float(instrument.taker_fee)
        qty = ceil_to(
            max(least, floor * 1.05 / price, floor / ((1 - 1.5 * fee) * stop), step), step
        )
        for _ in range(100):
            leg = Leg(price, qty)
            if not self._too_small(instrument, leg, stop) and not self._unsellable(
                instrument, [leg], stop
            ):
                break
            qty = round(qty + step, 12)
        else:
            return None, "unsellable after the fee taken in the coin"
        eq = self.equity()
        meant = budget(parts, stop, self.rules, call.size, eq)
        risk = qty * (price - stop + self.rules.cost * price)
        if risk > LIFT * meant:
            return (
                None,
                f"below the venue minimum: {risk:.2f} at risk to clear it, "
                f"over {LIFT:g}x the call's {meant:.2f}",
            )
        if qty * price > self.rules.max_notional * eq:
            return (
                None,
                f"below the venue minimum: {qty * price:.2f} to clear it, over the notional cap",
            )
        return [leg], ""

    def _unsellable(self, instrument, legs: list[Leg], stop: float) -> bool:
        """Each leg, less a taker fee taken in the coin and floored to the step, must still sell
        at the stop: at least the venue's minimum quantity and notional."""
        step = float(instrument.size_increment)
        least = float(instrument.min_quantity) if instrument.min_quantity is not None else 0.0
        notional = instrument.min_notional
        floor = notional.as_double() if notional is not None else 0.0
        fee = float(instrument.taker_fee)
        for leg in legs:
            left = floor_to(leg.qty * (1 - fee), step)
            if left <= 0 or left < least or left * stop < floor:
                return True
        return False

    def _booked(self, instrument, legs: list[Leg], stop: float, guard) -> tuple[Any, float, str]:
        """The legs the book's verdict allows, the share it left them (0 uncapped), or why none."""
        if guard is None:
            return legs, 0.0, ""
        meant = sum(leg.qty * leg.price for leg in legs)
        verdict = guard(meant)
        if verdict.refused:
            return None, 0.0, f"book: {verdict.reason}, {verdict.detail}"
        share = capped(verdict, meant)
        if not share:
            return legs, 0.0, ""
        cut = self._cut(instrument, legs, share, stop)
        if cut is None:
            return None, 0.0, f"book: book_thin, {verdict.detail}, under the venue minimum"
        return cut, share, ""

    def _cut(self, instrument, legs: list[Leg], share: float, stop: float) -> list[Leg] | None:
        """The legs scaled by `share`, or one leg at the top when they fall under the minimum."""
        step = float(instrument.size_increment)
        cut = [Leg(leg.price, floor_to(leg.qty * share, step)) for leg in legs]
        if any(self._too_small(instrument, leg, stop) for leg in cut):
            cut = [Leg(legs[0].price, floor_to(sum(leg.qty for leg in legs) * share, step))]
        if self._too_small(instrument, cut[0], stop) or self._unsellable(instrument, cut, stop):
            return None
        return cut

    def _too_small(self, instrument, leg: Leg, stop: float) -> bool:
        least = float(instrument.min_quantity) if instrument.min_quantity is not None else 0.0
        notional = instrument.min_notional
        floor = notional.as_double() if notional is not None else 0.0
        fee = float(instrument.taker_fee)
        return (
            leg.qty <= 0
            or leg.qty < least
            or leg.qty * leg.price < floor * 1.05
            or leg.qty * (1 - 1.5 * fee) * stop < floor
        )

    # ---- events ----

    def on_filled(self, event: Any) -> None:
        oid = str(event.client_order_id)
        trade = self.trades.get(self._owner.get(oid, ""))
        if trade is None:
            return
        qty, px = float(event.last_qty), float(event.last_px)
        fee = float(event.commission.as_double()) if event.commission is not None else 0.0
        # Spot buys are charged in the coin on these venues and in the quote in a backtest.
        in_coin = event.commission is not None and event.commission.currency != event.currency
        if oid in trade.legs:
            trade.spent += qty * px
            trade.filled += qty
            trade.held += qty - (fee if in_coin else 0.0)
            trade.cost += qty * px + (0.0 if in_coin else fee)
            trade.entry = trade.spent / trade.filled
            if trade.status != "open":
                trade.status, trade.opened_ms = "open", self.now_ms()
            if trade.closing != "halt":
                trade.closing = ""
            trade.peak = max(trade.peak, trade.entry)
            if not self._order_working(oid):
                self._drop(trade, oid)
                order = self.s.cache.order(ClientOrderId(oid))
                if order is not None and trade.filled > float(order.filled_qty) + 1e-12:
                    self._news(trade, "added")
            if self.halt.halted or trade.closing == "halt":
                self.sell_all(trade, "halt")
            else:
                self.protect(trade)
        else:
            trade.held = max(0.0, trade.held - qty)
            trade.proceeds += qty * px - (0.0 if in_coin else fee)
            if oid == trade.stop_id:
                self._cancel(trade.target_id)
                trade.closing = trade.closing or self._stop_reason(trade)
            elif oid == trade.target_id:
                self._cancel(trade.stop_id)
                trade.closing = trade.closing or f"TARGET +{trade.target_pct:.0%}"
            if self._dust(trade):
                self._finish(trade)
            elif oid in trade.exits and not trade.closing:
                self.protect(trade)
        self.save()

    def on_done(self, event: Any) -> None:
        """An order cancelled, expired, rejected or denied.

        A leg: the call expires if nothing filled. A sale: the holding is protected
        again and the sale retried. The stop or target, not replaced by us: re-placed.
        """
        oid = str(event.client_order_id)
        trade = self.trades.get(self._owner.get(oid, ""))
        if trade is None:
            return
        ours = oid in self._asked
        self._asked.discard(oid)
        refused = type(event).__name__ in ("OrderDenied", "OrderRejected")
        last = trade.working == [oid]
        if refused and last and trade.status == "waiting" and not trade.closing:
            word = "denied" if type(event).__name__ == "OrderDenied" else "rejected"
            trade.closing = f"{word}: {getattr(event, 'reason', '')}"

        if ours:
            pass
        elif oid in trade.exits and not self._dust(trade):
            self._refused_sale(trade)
        elif (
            oid in (trade.stop_id, trade.target_id) and not trade.closing and not self._dust(trade)
        ):
            self.protect(trade)
        if oid not in trade.working:
            self.save()
            return
        self._drop(trade, oid)
        if trade.status == "waiting" and not trade.working:
            trade.status, trade.reason = "expired", trade.closing or "not filled in time"
            self._book(trade)
            refused = trade.reason.startswith(("denied:", "rejected:"))
            self._news(trade, "refused" if refused else "expired")
        elif trade.status == "open" and self._dust(trade) and not trade.working:
            self._finish(trade)
        self.save()

    def _refused_sale(self, trade: Trade) -> None:
        if self._selling(trade):
            return
        why = trade.closing or "partial"
        trade.retries += 1
        trade.retry_ms = self.now_ms() + 60_000 * 2 ** min(trade.retries - 1, 5)
        trade.retry = why if trade.retries <= SALE_RETRIES else ""
        if not self.halt.halted:
            trade.closing = ""
        if not trade.retry:
            self.s.log.error(
                f"{trade.instrument}: sale refused {trade.retries}x; kept under a stop"
            )
        self.protect(trade)

    def _selling(self, trade: Trade) -> bool:
        return any(self._order_working(oid) for oid in trade.exits)

    def _drop(self, trade: Trade, oid: str) -> None:
        if oid in trade.working:
            trade.working.remove(oid)

    # ---- protection ----

    def _sell_qty(self, trade: Trade, instrument) -> float:
        """What the fills left in the wallet, fee in the coin taken off: what is held."""
        held = trade.held
        position = self._position(trade)
        if position is not None:
            have = min(float(position.quantity), float(holding(position)))
            held = min(held, have) if held else have
        return Venue.of(instrument).round_volume(held * (1 - self.haircut))

    def _sale_qty(self, trade: Trade, instrument) -> float:
        """What one market sale may ask for now: held and free. A sale for more is refused
        whole, and coin locked by a working sell, or a wallet update not yet in, is not free."""
        held = self._sell_qty(trade, instrument)
        position = self._position(trade)
        if position is None:
            return held
        most = sellable(self.s, position)
        return 0.0 if most is None else min(held, float(most))

    def _position(self, trade: Trade):
        for p in self.s.cache.positions_open(
            instrument_id=InstrumentId.from_str(trade.instrument), strategy_id=self.s.id
        ):
            return p
        return None

    def protect(self, trade: Trade) -> None:
        """One stop and one target over everything held, replacing whatever was there."""
        instrument = self.s.cache.instrument(InstrumentId.from_str(trade.instrument))
        qty = self._sell_qty(trade, instrument)
        self._cancel(trade.stop_id)
        self._cancel(trade.target_id)
        trade.stop_id = trade.target_id = ""
        if qty <= 0:
            return
        tick = float(instrument.price_increment)
        trade.target = ceil_to(trade.entry * (1 + trade.target_pct), tick)
        local = emulation(self.s, instrument.id)
        stop = self.s.order_factory.stop_market(
            instrument_id=instrument.id,
            order_side=OrderSide.SELL,
            quantity=instrument.make_qty(qty),
            trigger_price=instrument.make_price(trade.stop),
            time_in_force=TimeInForce.GTC,
            reduce_only=True,
            **local,
        )
        target = self.s.order_factory.limit(
            instrument_id=instrument.id,
            order_side=OrderSide.SELL,
            quantity=instrument.make_qty(qty),
            price=instrument.make_price(trade.target),
            time_in_force=TimeInForce.GTC,
            reduce_only=True,
            **local,
        )
        for order in (stop, target):
            self._owner[str(order.client_order_id)] = trade.instrument
            self.s.submit_order(order)
        trade.stop_id, trade.target_id = str(stop.client_order_id), str(target.client_order_id)

    def _order_working(self, oid: str) -> bool:
        order = self.s.cache.order(ClientOrderId(oid)) if oid else None
        return order is not None and (order.is_open or getattr(order, "is_emulated", False))

    def _cancel(self, oid: str) -> None:
        order = self.s.cache.order(ClientOrderId(oid)) if oid else None
        if order is not None and (order.is_open or getattr(order, "is_emulated", False)):
            self._asked.add(oid)
            self.s.cancel_order(order)

    # ---- management, once per bar of the managing clock ----

    def manage(self, instrument_id: InstrumentId, high: float, close: float) -> None:
        trade = self.trades.get(str(instrument_id))
        if trade is None or not trade.live or trade.closing:
            return
        now = self.now_ms()
        r = self.rules
        if trade.retry and now >= trade.retry_ms and not self._selling(trade):
            why, trade.retry = trade.retry, ""
            if why == "partial":
                trade.partial_done = False
            else:
                self.sell_all(trade, why)
                self.save()
                return
        if trade.working and now - trade.added_ms >= r.fill_hours * HOUR_MS:
            for oid in list(trade.working):
                self._cancel(oid)
            if trade.status == "waiting":
                trade.closing = f"not filled within {r.fill_hours:g}h"
        if trade.status != "open":
            self.save()
            return
        if not trade.stop_id:
            if not self._selling(trade) and not self._dust(trade):
                self.protect(trade)
            self.save()
            return
        # Here, not in the trail: a bar that sells half skips the trail and its high still counts.
        trade.peak = max(trade.peak or trade.entry, high)
        if now - trade.opened_ms >= r.max_hold_days * DAY_MS:
            self.sell_all(trade, f"max hold {r.max_hold_days:g} days")
        elif self._partial(trade, close):
            pass
        elif trade.to_break_even:
            self.break_even(trade)
        else:
            self._trail(trade, high, close)
        self.save()

    def partial_now(self, trade: Trade, px: float) -> bool:
        """The partial sold at market now, short of its level: a book exit."""
        done = self._partial(trade, px, early=True)
        self.save()
        return done

    def hold(self, trade: Trade, want: float, until_ms: int) -> None:
        """Lower the trailed stop to `want` and keep the trail off it until `until_ms`."""
        instrument = self.s.cache.instrument(InstrumentId.from_str(trade.instrument))
        trade.hold_ms = until_ms
        self._move_stop(trade, instrument, want)
        self.save()

    def _partial(self, trade: Trade, px: float, early: bool = False) -> bool:
        r = self.rules
        if not r.partial or trade.partial_done:
            return False
        if not early and px < trade.entry * (1 + r.partial_at):
            return False
        instrument = self.s.cache.instrument(InstrumentId.from_str(trade.instrument))
        held = self._sell_qty(trade, instrument)
        qty = Venue.of(instrument).round_volume(trade.held * r.partial)
        if self._sale_qty(trade, instrument) < min(qty, held):
            self.s.log.info(f"{trade.instrument}: up, coin not free yet; part sold later")
            return False
        trade.partial_done = True
        if qty * px < r.min_sale or (held - qty) * trade.stop < r.min_sale:
            self.s.log.info(f"{trade.instrument}: up, too small to sell part; kept whole")
            return False
        self._cancel(trade.stop_id)
        self._cancel(trade.target_id)
        trade.stop_id = trade.target_id = ""
        self._market_sell(trade, instrument, min(qty, held))
        self.s.log.info(f"{trade.instrument}: TOOK PROFIT on {r.partial:.0%} at {px}")
        if not early and self.on_partial is not None:
            self.on_partial(trade, px)
        return True

    def _trail(self, trade: Trade, high: float, px: float) -> None:
        r = self.rules
        trade.peak = max(trade.peak or trade.entry, high)
        if self.now_ms() < trade.hold_ms:
            return
        instrument = self.s.cache.instrument(InstrumentId.from_str(trade.instrument))
        tick = float(instrument.price_increment)
        want = trailed(
            side=1,
            close=trade.peak,
            stop=trade.stop,
            offset=r.trail * trade.peak,
            entry=trade.entry,
            initial=trade.first_stop,
            arm=r.trail_after * trade.entry,
        )
        if want is None:
            return
        want = floor_to(want, tick)
        if want <= trade.stop * (1 + r.trail_step):
            return
        if px <= want:
            self.sell_all(trade, "TRAILING STOP")
            return
        first, trade.trailing = not trade.trailing, True
        self._move_stop(trade, instrument, want)
        if first:
            self._news(trade, "trailing")

    def _news(self, trade: Trade, kind: str) -> None:
        if self.on_news is not None:
            self.on_news(trade, kind)

    @staticmethod
    def _stop_reason(trade: Trade) -> str:
        if trade.trailing:
            return "TRAILING STOP"
        return "BREAK-EVEN STOP" if trade.break_even else "STOP"

    def _move_stop(self, trade: Trade, instrument, want: float) -> None:
        trade.stop = want
        order = self.s.cache.order(ClientOrderId(trade.stop_id)) if trade.stop_id else None
        if order is not None and self._order_working(trade.stop_id):
            self.s.modify_order(order, trigger_price=instrument.make_price(want))
        else:
            self.protect(trade)

    # ---- the BTC filter turning off ----

    def break_even_stop(self, trade: Trade) -> float:
        """The average buy plus 0.3% for both sides' fees, up to the tick."""
        instrument = self.s.cache.instrument(InstrumentId.from_str(trade.instrument))
        return ceil_to(trade.entry * 1.003, float(instrument.price_increment))

    def market_turn(self, on: bool, protect: bool = True) -> list[str]:
        """Once per turn of the filter from on to off, mark the open scanner trades in profit.

        With `protect` off nothing moves; the trades that would have are returned.
        """
        was, self.market_on = self.market_on, on
        if was is None or was == on:
            if was is None:
                self.save()
            return []
        if on:
            self.s.log.info(f"{self.rule}: market filter on again")
            self.save()
            return []
        marked = []
        for trade in self.trades.values():
            if trade.status != "open" or trade.closing or not trade.source.startswith("scanner"):
                continue
            want = self.break_even_stop(trade)
            px = price_of(self.s, InstrumentId.from_str(trade.instrument))
            if want > trade.stop and px is not None and px > want:
                trade.to_break_even = protect
                marked.append(trade)
        names = ", ".join(f"{t.instrument} stop {t.stop}" for t in marked) or "none in profit"
        if not protect:
            self.s.log.info(f"{self.rule}: MARKET FILTER OFF, stops kept, break-even off: {names}")
            self.save()
            return [t.instrument for t in marked]
        self.s.log.info(f"{self.rule}: MARKET FILTER OFF, break-even stops for {names}")
        self.save()
        for trade in marked:
            self.break_even(trade)
        return []

    def break_even(self, trade: Trade) -> None:
        """Cancel the unfilled buys, then raise the stop to break-even, or sell if under it."""
        if not trade.to_break_even or trade.status != "open" or trade.closing:
            return
        for oid in list(trade.working):
            self._cancel(oid)
        want = self.break_even_stop(trade)
        if want <= trade.stop:
            trade.to_break_even = False
            self.save()
            return
        iid = InstrumentId.from_str(trade.instrument)
        px = price_of(self.s, iid)
        if px is None:
            return
        trade.to_break_even = False
        if px <= want:
            self.sell_all(trade, "BREAK-EVEN STOP")
        else:
            old = trade.stop
            trade.break_even = True
            self._move_stop(trade, self.s.cache.instrument(iid), want)
            self.s.log.info(f"{trade.instrument}: stop to break-even {old} -> {want}")
            self._news(trade, "break_even")
        self.save()

    def sell_all(self, trade: Trade, why: str) -> None:
        if trade.retries > SALE_RETRIES and not self.halt.halted:
            return
        instrument = self.s.cache.instrument(InstrumentId.from_str(trade.instrument))
        qty = self._sale_qty(trade, instrument)
        if qty <= 0 and not self._dust(trade):
            self._not_free(trade, why)
            return
        for oid in list(trade.working):
            self._cancel(oid)
        self._cancel(trade.stop_id)
        self._cancel(trade.target_id)
        trade.stop_id = trade.target_id = ""
        trade.closing = why
        if qty > 0:
            self._market_sell(trade, instrument, qty)
        elif not trade.working:
            self._finish(trade)

    def _not_free(self, trade: Trade, why: str) -> None:
        """Held but not free to sell: the stop stays, and the sale is asked again later."""
        for oid in list(trade.working):
            self._cancel(oid)
        trade.retries += 1
        trade.retry_ms = self.now_ms() + 60_000 * 2 ** min(trade.retries - 1, 5)
        trade.retry = why if trade.retries <= SALE_RETRIES else ""
        self.s.log.warning(f"{trade.instrument}: {why}; coin not free, kept under a stop")

    def _market_sell(self, trade: Trade, instrument, qty: float) -> None:
        order = self.s.order_factory.market(
            instrument_id=instrument.id,
            order_side=OrderSide.SELL,
            quantity=instrument.make_qty(qty),
            reduce_only=True,
        )
        oid = str(order.client_order_id)
        trade.exits.append(oid)
        self._owner[oid] = trade.instrument
        self.s.submit_order(order)

    # ---- closing ----

    def _dust(self, trade: Trade) -> bool:
        instrument = self.s.cache.instrument(InstrumentId.from_str(trade.instrument))
        if instrument is None:
            return True
        return self._sell_qty(trade, instrument) * trade.stop < 1.0

    def _finish(self, trade: Trade) -> None:
        for oid in list(trade.working):
            self._cancel(oid)
        if trade.working:
            trade.closing = trade.closing or "sold"
            return
        self._cancel(trade.stop_id)
        self._cancel(trade.target_id)
        trade.status = "closed"
        trade.reason = trade.closing or "sold on the exchange"
        trade.pnl = trade.proceeds - trade.cost
        self.realised += trade.pnl
        self._book(trade)

    def closed_elsewhere(self, instrument: str, pnl: float, why: str) -> None:
        """Book an open trade whose position another component closed, at the position's
        realised P&L, and cancel what this rule still had working on it."""
        trade = self.trades.get(instrument)
        if trade is None or trade.status != "open":
            return
        for oid in [*trade.working, trade.stop_id, trade.target_id, *trade.exits]:
            self._cancel(oid)
        trade.working.clear()
        trade.stop_id = trade.target_id = ""
        trade.held = 0.0
        trade.status = "closed"
        trade.reason = trade.closing = why
        trade.pnl = pnl
        trade.proceeds = trade.cost + pnl
        self.realised += pnl
        self._book(trade)
        self.save()

    def _book(self, trade: Trade) -> None:
        trade.closed_ms = self.now_ms()
        self.trades.pop(trade.instrument, None)
        self.closed.append(trade)
        r_mult = trade.pnl / trade.risk if trade.risk else 0.0
        self.s.log.info(
            f"{trade.instrument}: {trade.status.upper()} ({trade.reason}), "
            f"P&L {trade.pnl:+.2f} ({r_mult:+.2f}R) [{trade.source}]"
        )
        if trade.status != "closed":
            refusal(self.s, rule=self.rule, why="unfilled", source=trade.source)
            return
        refusal(
            self.s, rule=self.rule, why="closed", side=1, source=trade.source,
            symbol=trade.instrument.split(".")[0], hour=trade.hour or None, reason=trade.reason,
            pnl=trade.pnl, r=trade.pnl / trade.risk if trade.risk else None,
            pct=trade.pnl / trade.cost if trade.cost else None,
        )  # fmt: skip
        if self.on_closed is not None:
            self.on_closed(trade)

    # ---- the rule's own equity, and its halt ----

    def open_value(self) -> float:
        value = 0.0
        for trade in self.trades.values():
            if trade.status != "open":
                continue
            px = price_of(self.s, InstrumentId.from_str(trade.instrument)) or trade.entry
            value += px * trade.held + trade.proceeds - trade.cost
        return value

    def equity(self) -> float:
        return self.halt.equity(self.realised, self.open_value() + self.elsewhere_pnl())

    def check_halt(self) -> str:
        """Halt at the drawdown, and while halted sell any open trade not already being sold."""
        why = self.halt.check(self.equity())
        if why:
            self.s.log.error(f"{self.rule}: HALT, {why}: selling only this rule's trades")
            sig.publish(self.s, trip_alert(
                str(self.s.config.instrument_id), "longs", why, "selling the longs", "by hand",
            ))  # fmt: skip
        if not self.halt.halted:
            return why
        for trade in list(self.trades.values()):
            if trade.status == "waiting":
                for oid in list(trade.working):
                    self._cancel(oid)
                trade.closing = "halt"
            elif trade.live and not self._selling(trade):
                self.sell_all(trade, "halt")
        self.save()
        return why

    def reconcile(self, theirs: Callable[[Any], bool] | None = None) -> None:
        """After a restart: adopt this strategy's positions the record lost, cancel its
        orders it does not know, and protect any held trade whose stop is gone. An
        instrument `theirs` names belongs to another leg of the strategy and is left alone."""
        known = set(self._owner)
        other = theirs or (lambda _iid: False)
        for order in self.s.cache.orders_open(strategy_id=self.s.id):
            if str(order.client_order_id) not in known and not other(order.instrument_id):
                self.s.log.warning(f"cancelling {order.client_order_id}: not in the record")
                self.s.cancel_order(order)
        for position in self.s.cache.positions_open(strategy_id=self.s.id):
            if other(position.instrument_id):
                continue
            key = str(position.instrument_id)
            trade = self.trades.get(key)
            if trade is None:
                trade = self._adopt(position)
            if trade.status == "open" and not trade.working and self._dust(trade):
                self._forget(trade)
                continue
            if trade.status == "open" and not self._order_working(trade.stop_id):
                if self.halt.halted:
                    self.sell_all(trade, "halt")
                elif not self._selling(trade):
                    self.protect(trade)
        self.save()

    def _forget(self, trade: Trade) -> None:
        """A leftover under the venue's minimum order: no stop can sell it, so it leaves the
        record unbooked and uncarded, and stops holding a place under the position cap."""
        self._cancel(trade.stop_id)
        self._cancel(trade.target_id)
        self.trades.pop(trade.instrument, None)
        self.s.log.warning(f"{trade.instrument}: {trade.held} left is dust; dropped, no stop")
        refusal(self.s, rule=self.rule, why="dust", side=1, symbol=trade.instrument.split(".")[0])

    def _adopt(self, position: Any) -> Trade:
        entry = float(position.avg_px_open)
        held = float(position.quantity)
        trade = Trade(
            id=self.next_id, instrument=str(position.instrument_id), source="adopted",
            lo=entry, hi=entry, stop=entry * (1 - self.rules.stop_below),
            first_stop=entry * (1 - self.rules.stop_below), target_pct=0.30,
            added_ms=int(position.ts_opened) // 1_000_000, status="open",
            opened_ms=int(position.ts_opened) // 1_000_000, filled=held, spent=entry * held,
            held=held, cost=entry * held, entry=entry, peak=entry,
        )  # fmt: skip
        self.next_id += 1
        self.trades[trade.instrument] = trade
        self.s.log.warning(f"{trade.instrument}: adopted {held} at {entry}, not in the record")
        return trade

    def save(self) -> None:
        try:
            self.s.cache.add(f"room.calls.{self.s.id}", self.state())
        except Exception as exc:
            self.s.log.warning(f"could not keep the calls: {exc}")
