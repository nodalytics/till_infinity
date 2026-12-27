"""Cash-and-carry: long a coin's spot, short its linear perp in matched coin units.

Spot leads, post-only at its touch; the perp follows the spot held, post-only for
`hedge_wait_seconds` then at market. A hedge missing after `naked_seconds` closes both legs.
The rule and its thresholds are quant-research `research/docs/funding-carry-prereg.md`.
"""

from __future__ import annotations

import os
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from typing import Any

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import FundingRateUpdate, QuoteTick
from nautilus_trader.model.enums import OrderSide, OrderType, TimeInForce
from nautilus_trader.model.identifiers import InstrumentId, Symbol
from nautilus_trader.trading.strategy import Strategy

from .. import _spot
from .._record import closed_by, guarded

TIMER = "carry_check"
DAY_NS = 86_400 * 10**9

FLAT, ENTERING, HELD, EXITING = "flat", "entering", "held", "exiting"


class CarryConfig(StrategyConfig, frozen=True):
    """`instrument_id` is the spot leg; fractions are of notional unless named otherwise."""

    instrument_id: InstrumentId
    #: The linear perp on the same coin; derived from a Bybit `-SPOT` symbol when None.
    perp_id: InstrumentId | None = None
    #: Notional per coin as a share of the account's total quote balance;
    #: `TRADING_CARRY_EQUITY_SHARE` in (0, 1] overrides it on a deployed desk.
    equity_share: float = 0.01
    #: The short's leverage, as set at the venue; the margin limit is read against it.
    leverage: int = 1
    #: Close both legs when the short has lost this share of its margin (1/leverage). Held
    #: here, not by isolated margin: a unified account's margin mode is account-wide.
    margin_limit: float = 0.5
    lookback_days: float = 7.0
    hold_days: float = 30.0
    #: Expected funding over the hold, less the round trip, must clear this to enter.
    min_edge: float = 0.005
    #: Leave when the last `turn_days` of funding sum negative; 0 is off.
    turn_days: float = 3.0
    #: Bybit VIP 0: spot 0.1% either side, linear maker 0.02% and taker 0.055%.
    spot_fee: float = 0.001
    perp_maker_fee: float = 0.0002
    perp_taker_fee: float = 0.00055
    #: The spot rests post-only this long, re-pegged to its touch, then goes at market.
    entry_wait_seconds: float = 120.0
    #: The perp rests post-only this long against an unhedged fill, then crosses.
    hedge_wait_seconds: float = 10.0
    #: An unhedged spot fill older than this is sold at market.
    naked_seconds: float = 60.0
    #: After a forced close - an unhedged spot or the margin limit - no entry for this long.
    retry_seconds: float = 3600.0
    check_seconds: float = 5.0
    #: Funding history is re-read this often; the live rate fills in between.
    history_seconds: float = 3600.0
    close_positions_on_stop: bool = False


def perp_of(spot_id: InstrumentId) -> InstrumentId:
    """`SOLUSDT-SPOT.BYBIT` to `SOLUSDT-LINEAR.BYBIT`."""
    symbol = spot_id.symbol.value.removesuffix("-SPOT") + "-LINEAR"
    return InstrumentId(Symbol(symbol), spot_id.venue)


def share(configured: float) -> float:
    """`TRADING_CARRY_EQUITY_SHARE` when it reads as a number in (0, 1], else `configured`."""
    raw = (os.environ.get("TRADING_CARRY_EQUITY_SHARE") or "").strip()
    try:
        value = float(raw) if raw else configured
    except ValueError:
        return configured
    return value if 0.0 < value <= 1.0 else configured


def carry_legs(spot_id: InstrumentId) -> tuple[InstrumentId, ...]:
    return (perp_of(spot_id),)


def daily_mean(stamps: dict[int, float], now_ns: int, days: float) -> float | None:
    """Funding a short received per day over the last `days`, or None when the stamps
    cover under 90% of the window: a coin listed yesterday has no week to average."""
    start = now_ns - int(days * DAY_NS)
    inside = sorted(t for t in stamps if start < t <= now_ns)
    if not inside or inside[-1] - inside[0] < 0.9 * days * DAY_NS - 12 * 3600 * 10**9:
        return None
    return sum(stamps[t] for t in inside) / days


def round_trip(spot_fee: float, perp_fee: float, spot_spread: float) -> float:
    """Both legs in and out with the perp resting: four fees and the spot spread once."""
    return 2 * spot_fee + 2 * perp_fee + spot_spread


def decide(
    held: bool,
    expected: float | None,
    turned: float | None,
    cost: float,
    min_edge: float,
    expired: bool,
) -> str:
    """enter, wait, hold, renew or exit. `expected` is funding over the hold; `turned` the
    funding of the last `turn_days`, None when that exit is off or unread."""
    if expected is None:
        return "hold" if held else "wait"
    want = expected - cost > min_edge
    if not held:
        return "enter" if want else "wait"
    if turned is not None and turned < 0:
        return "exit"
    if expired:
        return "renew" if want else "exit"
    return "hold"


def margin_used(entry: float, mark: float, leverage: int) -> float:
    """Share of an isolated short's margin its loss has eaten at `mark`."""
    return max(0.0, (mark / entry - 1.0) * leverage)


def hedge_for(spot_held: Decimal, step: Decimal) -> Decimal:
    """The perp position that hedges `spot_held`: short, floored to the perp's lot."""
    return -(spot_held / step).to_integral_value(rounding=ROUND_DOWN) * step


def buy_for(perp_qty: Decimal, spot_fee: float, spot_step: Decimal) -> Decimal:
    """The spot buy that leaves `perp_qty` in the wallet once Bybit takes its fee in coin."""
    want = perp_qty / (Decimal(1) - Decimal(str(spot_fee)))
    return (want / spot_step).to_integral_value(rounding=ROUND_CEILING) * spot_step


@dataclass
class Funding:
    """Funding the short received, quote currency: settled stamps times the position held."""

    received: float = 0.0
    stamps: int = 0

    def settle(self, rate: float, perp_qty: float, price: float) -> float:
        paid = -perp_qty * price * rate
        self.received += paid
        self.stamps += 1
        return paid


@dataclass
class Touch:
    bid: float = 0.0
    ask: float = 0.0

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def ok(self) -> bool:
        return 0.0 < self.bid < self.ask


class Carry(Strategy):
    """Holds spot against a short perp on one coin while funding pays more than the trip."""

    #: Hedged, so outside `TRADING_MAX_POSITIONS`: its legs net to no directional bet.
    HEDGED = True

    def __init__(self, config: CarryConfig) -> None:
        super().__init__(config)
        self.spot_id = config.instrument_id
        self.perp_id = config.perp_id or perp_of(config.instrument_id)
        self.touch = {self.spot_id: Touch(), self.perp_id: Touch()}
        self.stamps: dict[int, float] = {}
        self.funding = Funding()
        self.phase = FLAT
        self.target = Decimal(0)
        self.urgent = False
        #: A forced exit is running: set only by `_begin_exit(urgent=True)`.
        self.forced = False
        self.held_since: int | None = None
        self.entry_px: float | None = None
        self.leader_id: Any = None
        self.leader_since: int | None = None
        self.follower_id: Any = None
        self.naked_since: int | None = None
        self.post_out = Counter()
        self.counts: Counter[str] = Counter()
        self._next: tuple[int, float] | None = None
        self._last_history = 0
        self.cool_until = 0
        self.why = ""

    # ---------------------------------------------------------------- lifecycle

    def on_start(self) -> None:
        for iid in (self.spot_id, self.perp_id):
            if self.cache.instrument(iid) is None:
                self.log.error(f"no instrument {iid}; carry needs both legs loaded")
                self.stop()
                return
            self.subscribe_quote_ticks(iid)
        self.subscribe_funding_rates(self.perp_id)
        self._request_history()
        held = self._perp_held()
        if self._spot_held() > 0 or held != 0:
            self.phase = HELD
            self.target = self._spot_held()
            opened = self._perp_position()
            self.held_since = opened.ts_opened if opened is not None else self.clock.timestamp_ns()
            self.entry_px = float(opened.avg_px_open) if opened is not None else None
            self.log.info(f"adopted a held carry: spot {self.target}, perp {held}")
        self.clock.set_timer(
            TIMER, timedelta(seconds=self.config.check_seconds), callback=self._on_timer
        )

    def on_stop(self) -> None:
        if TIMER in self.clock.timer_names:
            self.clock.cancel_timer(TIMER)
        for oid in (self.leader_id, self.follower_id):
            self._cancel(oid)
        if self.config.close_positions_on_stop:
            for iid in (self.spot_id, self.perp_id):
                for position in self.cache.positions_open(instrument_id=iid, strategy_id=self.id):
                    _spot.close(self, position)

    def _request_history(self) -> None:
        now = datetime.fromtimestamp(self.clock.timestamp_ns() / 1e9, tz=UTC)
        self.request_funding_rates(
            self.perp_id, now - timedelta(days=self.config.lookback_days + 1)
        )
        self._last_history = self.clock.timestamp_ns()

    # ---------------------------------------------------------------- data

    @guarded
    def on_quote_tick(self, tick: QuoteTick) -> None:
        at = self.touch.get(tick.instrument_id)
        if at is not None:
            at.bid, at.ask = float(tick.bid_price), float(tick.ask_price)

    @guarded
    def on_historical_data(self, data: Any) -> None:
        for row in data if isinstance(data, list) else [data]:
            if isinstance(row, FundingRateUpdate) and row.instrument_id == self.perp_id:
                self.stamps[row.ts_event] = float(row.rate)

    @guarded
    def on_funding_rate(self, update: FundingRateUpdate) -> None:
        nxt = update.next_funding_ns
        if self._next is not None and nxt and nxt > self._next[0]:
            stamp, rate = self._next
            self.stamps.setdefault(stamp, rate)
            perp = self._perp_held()
            at = self.touch[self.perp_id]
            if perp != 0 and at.ok:
                paid = self.funding.settle(rate, float(perp), at.mid)
                self.log.info(
                    f"funding stamp {rate:+.6f} on perp {perp}: {paid:+.4f}, "
                    f"{self.funding.received:+.4f} over {self.funding.stamps} stamp(s)"
                )
        if nxt:
            self._next = (nxt, float(update.rate))

    @guarded
    def on_order_filled(self, event: Any) -> None:
        self.post_out[event.instrument_id] = 0
        self.log.info(
            f"filled {event.order_side.name} {event.last_qty} {event.instrument_id} at "
            f"{event.last_px}: spot {self._spot_held()}, perp {self._perp_held()}"
        )

    @guarded
    def on_position_closed(self, event: Any) -> None:
        """A leg closed by another component ends the carry: the other leg goes at market,
        and no entry for `retry_seconds`, or the pair re-opens into the same close."""
        why = closed_by(self, event.closing_order_id)
        if not why:
            return
        self.counts["closed_by_book"] += 1
        self.log.warning(
            f"{event.instrument_id} {why}: closing the pair, "
            f"no entry for {self.config.retry_seconds:g}s"
        )
        self._begin_exit(urgent=True)

    # ---------------------------------------------------------------- positions

    def _spot_position(self) -> Any:
        found = self.cache.positions_open(instrument_id=self.spot_id, strategy_id=self.id)
        return found[0] if found else None

    def _perp_position(self) -> Any:
        found = self.cache.positions_open(instrument_id=self.perp_id, strategy_id=self.id)
        return found[0] if found else None

    def _spot_held(self) -> Decimal:
        position = self._spot_position()
        if position is None or not position.is_long:
            return Decimal(0)
        qty = position.quantity.as_decimal()
        if _spot.spot(self, self.spot_id):
            qty = min(qty, _spot.holding(position))
        return max(qty, Decimal(0))

    def _perp_held(self) -> Decimal:
        position = self._perp_position()
        return position.signed_decimal_qty() if position is not None else Decimal(0)

    # ---------------------------------------------------------------- the check

    @guarded
    def _on_timer(self, _event: object) -> None:
        self.check()

    def check(self) -> None:
        now = self.clock.timestamp_ns()
        if now - self._last_history >= self.config.history_seconds * 1e9:
            self._request_history()
        spot, perp = self.touch[self.spot_id], self.touch[self.perp_id]
        if not (spot.ok and perp.ok):
            self._say("waiting for both legs to quote")
            return
        self._guard_margin(perp)
        self._decide(now, spot)
        self._hedge(now, perp)
        self._lead(now, spot)
        if self.phase in (ENTERING, EXITING) and self._settled():
            self.phase = HELD if self.phase == ENTERING and self._spot_held() > 0 else FLAT
            self.urgent = self.forced = False
            if self.phase == FLAT:
                self.held_since = self.entry_px = None
            self.log.info(
                f"carry {self.phase}: spot {self._spot_held()}, perp {self._perp_held()}, "
                f"funding received {self.funding.received:+.4f}"
            )
        if self.phase == HELD:
            self.target = self._spot_held()

    def _settled(self) -> bool:
        lead = self.target - self._spot_held()
        return self.leader_id is None and self.follower_id is None and not self._leader_wanted(lead)

    def _guard_margin(self, perp: Touch) -> None:
        position = self._perp_position()
        if position is None or not position.is_short or self.forced:
            return
        used = margin_used(float(position.avg_px_open), perp.mid, self.config.leverage)
        if used >= self.config.margin_limit:
            self.counts["margin_close"] += 1
            self.log.warning(
                f"short has used {used:.0%} of its margin, past {self.config.margin_limit:.0%}: "
                "closing both legs at market"
            )
            self._begin_exit(urgent=True)

    def _decide(self, now: int, spot: Touch) -> None:
        cfg = self.config
        if self.phase in (ENTERING, EXITING) or now < self.cool_until:
            return
        mean = daily_mean(self.stamps, now, cfg.lookback_days)
        expected = None if mean is None else mean * cfg.hold_days
        turned = None
        if cfg.turn_days > 0:
            recent = daily_mean(self.stamps, now, cfg.turn_days)
            turned = None if recent is None else recent * cfg.turn_days
        cost = round_trip(cfg.spot_fee, cfg.perp_maker_fee, (spot.ask - spot.bid) / spot.mid)
        held = self.phase == HELD
        expired = (
            held and self.held_since is not None and now - self.held_since >= cfg.hold_days * DAY_NS
        )
        verdict = decide(held, expected, turned, cost, cfg.min_edge, expired)
        if verdict == "wait":
            what = "unread" if expected is None else f"{expected:+.5f}"
            self._say(f"out: expected funding over the hold {what}, round trip {cost:.5f}")
        elif verdict == "renew":
            self.held_since = now
            self.log.info(f"carry renewed: expected {expected:+.5f} against {cost:.5f}")
        elif verdict == "exit":
            self.log.info(f"carry exit: expected {expected}, last days {turned}")
            self._begin_exit(urgent=False)
        elif verdict == "enter":
            self._begin_entry(now, spot, expected or 0.0, cost)

    def _begin_entry(self, now: int, spot: Touch, expected: float, cost: float) -> None:
        cfg = self.config
        perp = self.cache.instrument(self.perp_id)
        spot_inst = self.cache.instrument(self.spot_id)
        account = self.portfolio.account(self.spot_id.venue)
        total = account.balance_total(spot_inst.quote_currency) if account is not None else None
        if total is None:
            self._say("no quote balance to size from")
            return
        notional = share(cfg.equity_share) * total.as_double()
        step = perp.size_increment.as_decimal()
        qty = (Decimal(str(notional / spot.mid)) / step).to_integral_value(ROUND_DOWN) * step
        least = max(perp.min_quantity.as_decimal() if perp.min_quantity else step, step)
        if qty < least:
            self._say(f"{notional:.2f} of notional is under the perp's minimum {least}")
            return
        self.target = qty
        self.phase = ENTERING
        self.held_since = now
        self.entry_px = spot.mid
        self.leader_since = None
        self.counts["entries"] += 1
        self.log.info(
            f"carry enter: spot {qty} held against perp -{qty}, notional {notional:.2f}; "
            f"expected {expected:+.5f} over {cfg.hold_days}d against a round trip {cost:.5f}"
        )

    def _begin_exit(self, urgent: bool) -> None:
        self.forced = self.forced or urgent
        if urgent:
            now = self.clock.timestamp_ns()
            self.cool_until = max(self.cool_until, now + int(self.config.retry_seconds * 1e9))
        self.phase = EXITING
        self.target = Decimal(0)
        self.urgent = self.urgent or urgent
        self.leader_since = None
        if urgent:
            self._cancel(self.leader_id)
            self._cancel(self.follower_id)

    # ---------------------------------------------------------------- the legs

    def _working(self, oid: Any) -> Any:
        order = self.cache.order(oid) if oid is not None else None
        return order if order is not None and not order.is_closed else None

    def _cancel(self, oid: Any) -> None:
        order = self._working(oid)
        if order is not None and order.is_open and not order.is_pending_cancel:
            self.cancel_order(order)

    def _ended(self, oid: Any, instrument_id: InstrumentId) -> None:
        """Forget a finished order; one refused post-only steps the next a tick out."""
        closed = self.cache.order(oid) if oid is not None else None
        if closed is not None and closed.is_post_only and closed.filled_qty.as_double() == 0:
            self.post_out[instrument_id] += 1

    def _send(
        self, inst: Any, side: OrderSide, qty: Decimal, at: Touch, reduce: bool, tag: str
    ) -> Any:
        """At market when urgent, else post-only at the near touch."""
        if self.urgent:
            order = self.order_factory.market(
                instrument_id=inst.id,
                order_side=side,
                quantity=inst.make_qty(qty),
                reduce_only=reduce,
                tags=[tag],
            )
        else:
            order = self._post_only(inst, side, qty, at, reduce, tag)
        self.counts[f"{tag.lower()}_{'market' if self.urgent else 'post'}"] += 1
        self.submit_order(order)
        return order.client_order_id

    def _leader_wanted(self, lead: Decimal) -> bool:
        """Spot still to buy while entering, or to sell while exiting, above the minimum."""
        if self.phase == ENTERING and lead > 0:
            inst = self.cache.instrument(self.spot_id)
            least = inst.min_quantity.as_decimal() if inst.min_quantity else Decimal(0)
            step = inst.size_increment.as_decimal()
            return buy_for(lead, self.config.spot_fee, step) >= max(least, step)
        if self.phase == EXITING and lead < 0:
            return _spot.sellable(self, self._spot_position()) is not None
        return False

    def _hedge(self, now: int, perp: Touch) -> None:
        """Keep the perp at `hedge_for` the spot held; unwind the spot if it cannot."""
        cfg = self.config
        inst = self.cache.instrument(self.perp_id)
        step = inst.size_increment.as_decimal()
        gap = hedge_for(self._spot_held(), step) - self._perp_held()
        working = self._working(self.follower_id)
        if working is None:
            self._ended(self.follower_id, self.perp_id)
            self.follower_id = None
        if abs(gap) < step:
            self.naked_since = None
            if working is not None:
                self._cancel(self.follower_id)
            return
        if self.naked_since is None:
            self.naked_since = now
        waited = (now - self.naked_since) / 1e9
        if waited >= cfg.naked_seconds and gap < 0 and not self.forced:
            self.counts["naked_unwind"] += 1
            self.log.error(
                f"spot unhedged by {-gap} for {waited:.0f}s: selling the unhedged spot at market"
            )
            self._begin_exit(urgent=True)
            return
        late = waited >= cfg.hedge_wait_seconds
        if working is not None:
            if working.order_type == OrderType.LIMIT and (late or self.urgent):
                self._cancel(self.follower_id)
            elif working.order_type == OrderType.LIMIT and working.is_open:
                self._repeg(working, inst, perp)
            return
        side = OrderSide.SELL if gap < 0 else OrderSide.BUY
        reduce = side == OrderSide.BUY and self._perp_held() < 0
        urgent, self.urgent = self.urgent, self.urgent or late
        try:
            self.follower_id = self._send(inst, side, abs(gap), perp, reduce, "CARRY_HEDGE")
        finally:
            self.urgent = urgent

    def _lead(self, now: int, spot: Touch) -> None:
        """Work the spot toward `target`: post-only at the touch, at market when urgent."""
        cfg = self.config
        inst = self.cache.instrument(self.spot_id)
        if self.phase in (HELD, FLAT):
            self._cancel(self.leader_id)
            return
        working = self._working(self.leader_id)
        if working is None:
            self._ended(self.leader_id, self.spot_id)
            self.leader_id = None
        if self.naked_since is not None and self.phase == ENTERING:
            return  # no more spot until what is held is hedged
        lead = self.target - self._spot_held()
        if not self._leader_wanted(lead):
            self._cancel(self.leader_id)
            return
        if self.leader_since is None:
            self.leader_since = now
        waited = (now - self.leader_since) / 1e9
        if waited >= cfg.entry_wait_seconds and not self.urgent:
            self._overdue(waited)
            return
        if working is not None:
            if self.urgent and working.order_type == OrderType.LIMIT:
                self._cancel(self.leader_id)
            elif working.order_type == OrderType.LIMIT and working.is_open:
                self._repeg(working, inst, spot)
            return
        if lead > 0:
            qty = buy_for(lead, cfg.spot_fee, inst.size_increment.as_decimal())
            self.leader_id = self._send(inst, OrderSide.BUY, qty, spot, False, "CARRY_SPOT")
            return
        sellable = _spot.sellable(self, self._spot_position())
        if sellable is not None:
            qty = sellable.as_decimal()
            self.leader_id = self._send(inst, OrderSide.SELL, qty, spot, True, "CARRY_SPOT")

    def _overdue(self, waited: float) -> None:
        """The spot unfilled past `entry_wait_seconds`: the rest goes at market, and the
        perp follows it at market too."""
        self._cancel(self.leader_id)
        self.urgent = True
        self.counts["spot_overdue"] += 1
        self.log.warning(f"spot {self.phase} unfilled after {waited:.0f}s: the rest at market")

    def _price(self, inst: Any, side: OrderSide, at: Touch) -> float:
        """The near touch, a tick further out per post-only refusal since the last fill: the
        venue's book can sit a tick or two from the feed that priced the order."""
        out = self.post_out[inst.id] * float(inst.price_increment)
        return at.bid - out if side == OrderSide.BUY else at.ask + out

    def _post_only(
        self, inst: Any, side: OrderSide, qty: Decimal, at: Touch, reduce: bool, tag: str
    ) -> Any:
        price = self._price(inst, side, at)
        return self.order_factory.limit(
            instrument_id=inst.id,
            order_side=side,
            quantity=inst.make_qty(qty),
            price=inst.make_price(price),
            time_in_force=TimeInForce.GTC,
            post_only=True,
            reduce_only=reduce,
            tags=[tag],
        )

    def _repeg(self, order: Any, inst: Any, at: Touch) -> None:
        if order.is_pending_update or order.is_pending_cancel:
            return
        want = self._price(inst, order.side, at)
        behind = (
            want > float(order.price) if order.side == OrderSide.BUY else want < float(order.price)
        )
        if behind:
            self.modify_order(order, price=inst.make_price(want))
            self.counts["repegged"] += 1

    def _say(self, why: str) -> None:
        if why != self.why:
            self.why = why
            self.log.info(f"{self.spot_id}: {why}")
