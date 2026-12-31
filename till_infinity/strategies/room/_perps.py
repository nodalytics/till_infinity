"""room on a linear perp: a call's zone entered in GTC limit legs and managed, on either side.

`Shorts(side=-1)` is the short side; `side=1` holds the longs the venue chooser put on a perp.
Every fill moves one stop and one target over the whole position, both held by the venue as
reduce-only orders. Each entry carries `leverage=<n>`, which the venue sets on the symbol first.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from nautilus_trader.model.enums import OrderSide, PositionSide, TimeInForce, TriggerType
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId

from ...risk.overlap import cooling, holder
from ...risk.room.halt import SHORT_TRIPS, ShortLimits, ShortSwitch
from ...risk.room.market import Contract
from ...risk.room.watch import trip_alert, trip_reading
from ...risk.volstate import declined
from .. import _signal as sig
from .._book import capped
from .._exit import trailed
from .._record import decision, refusal
from .._spot import price_of
from ._calls import Call, Trade, ceil_to, floor_to

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
#: Nautilus's suffix for a Bybit linear perpetual.
LINEAR = "-LINEAR"
#: Every perp suffix room trades: Bybit's linear, Binance's USDⓈ-M. No spot symbol ends in one.
PERP_SUFFIXES = (LINEAR, "-PERP")


def is_perp(instrument_id: Any) -> bool:
    return str(instrument_id.symbol).endswith(PERP_SUFFIXES)


def bare(symbol: str) -> str:
    """The venue symbol under Nautilus's perp suffix: `ZKUSDT-PERP` -> `ZKUSDT`."""
    for suffix in PERP_SUFFIXES:
        if symbol.endswith(suffix):
            return symbol.removesuffix(suffix)
    return symbol


def short_zone(price: float) -> tuple[float, float]:
    """`price .. price * 1.036` at five significant figures: `room.zone` on the mirrored chart."""
    return float(f"{price:.5g}"), float(f"{price * 1.036:.5g}")


def worst_rise(high: Sequence[float], close: Sequence[float], hours: int) -> float:
    """The largest one-hour rise against a short over the last `hours`: high over prior close."""
    worst = 0.0
    for j in range(max(1, len(close) - hours), len(close)):
        worst = max(worst, high[j] / close[j - 1] - 1)
    return worst


def leverage_for(
    stop_distance: float,
    worst_move: float,
    venue_max: float,
    tier_max: float | None = None,
    *,
    k: float,
    cap: int,
    maintenance: float,
) -> int:
    """The highest whole leverage whose isolated liquidation, `1/L - maintenance` past entry,
    is at least `k` stop distances and the coin's worst recent hour away; within `cap`, the
    venue's max and its risk tier's, and never under 1. Distances are fractions of entry."""
    need = max(k * stop_distance, worst_move) + maintenance
    most = min(float(cap), venue_max, tier_max if tier_max else venue_max)
    return max(1, min(int(most), math.floor(1.0 / need) if need > 0 else int(most)))


def base_settle(symbol: str, instrument: Any = None) -> tuple[str, str]:
    """A perp's base and settle coin, from the instrument or else its venue symbol (`ZKPUSDT`,
    `ZKPPERP` for USDC); empty where neither says."""
    if instrument is not None:
        base = getattr(instrument, "base_currency", None)
        settle = getattr(instrument, "settlement_currency", None)
        if base is not None and settle is not None:
            return base.code, settle.code
    name = bare(symbol.split(".", maxsplit=1)[0])
    for tail, settle_code in (("USDT", "USDT"), ("PERP", "USDC"), ("USDC", "USDC")):
        if name.endswith(tail) and len(name) > len(tail):
            return name.removesuffix(tail), settle_code
    return "", ""


def instrument_for(side: int, base: str, contracts: Sequence[Contract]) -> Contract | None:
    """The contract a signal on `base` trades: the most liquid of its USDT and USDC perps.
    The one place a signal's instrument is chosen; only `side` -1 has a perp leg today."""
    mine = [c for c in contracts if c.base == base]
    if side >= 0 or not mine:
        return None
    return max(mine, key=lambda c: c.volume)


@dataclass(frozen=True, slots=True)
class ShortRules:
    """How a short call is sold and managed; prices are fractions, money the settle coin."""

    #: Legs as `(at, weight)`: `at` 0 is the zone bottom, the signal's close; 1 its top.
    split: tuple[tuple[float, float], ...] = ((0.0, 0.6), (0.5, 0.4))
    #: The stop past the zone's far edge: above it for a short, below it for a long.
    stop_past: float = 0.07
    risk_fraction: float = 0.0102
    #: Round-trip fees and slippage, used only to size.
    cost: float = 0.003
    max_notional: float = 0.10
    #: The live shorts' summed risk, the new call's included, as a share of capital; 0 is
    #: no limit. A count was not used: a 10-call cap refused 1,023 full calls in the research.
    max_risk: float = 0.15
    fill_hours: float = 24.0
    max_hold_days: float = 14.0
    trail_after: float = 0.15
    trail: float = 0.10
    trail_step: float = 0.003
    partial: float = 0.5
    partial_at: float = 0.10
    #: Shown on the alert; the venue client refuses an entry its margin mode does not match.
    margin: str = "isolated"
    #: What the venue triggers the stop on; `MARK_PRICE` keeps a perp's own wick off it.
    stop_trigger: str = "DEFAULT"


@dataclass(slots=True)
class ShortTrade(Trade):
    """`Trade` on a perp: `spent` is the entries' notional, `proceeds` the exits', `cost` the
    fees, and `peak` the best price since entry - the lowest for a short, highest for a long."""

    leverage: int = 1
    settle: str = "USDT"
    base: str = ""


def legs_of(
    call: Call, rules: ShortRules, tick: float, side: int = -1
) -> list[tuple[float, float]]:
    """`(price, weight)` per leg on the tick grid, nearest the price first: bottom up for a
    short, top down for a long."""
    near = call.lo if side < 0 else call.hi
    return [
        (round(round((near - side * at * (call.hi - call.lo)) / tick) * tick, 12), w)
        for at, w in rules.split
    ]


def stop_of(call: Call, rules: ShortRules, tick: float, side: int = -1) -> float:
    if side > 0:
        return floor_to(call.lo * (1 - rules.stop_past), tick)
    return ceil_to(call.hi * (1 + rules.stop_past), tick)


class Shorts:
    """Enters perp calls on one side and manages them on one strategy, which it reads but does
    not subclass. `name` keys its record and its refusals: `short` keeps the short side's."""

    def __init__(
        self,
        strategy: Any,
        rules: ShortRules,
        limits: ShortLimits,
        rule: str,
        side: int = -1,
        name: str = "short",
    ) -> None:
        self.s = strategy
        self.rules = rules
        self.rule = rule
        self.side, self.name = side, name
        self.entry_side = OrderSide.SELL if side < 0 else OrderSide.BUY
        self.exit_side = OrderSide.BUY if side < 0 else OrderSide.SELL
        #: Other managers on the same strategy, whose orders `reconcile` must leave alone.
        self.peers: list[Any] = []
        self.trades: dict[str, ShortTrade] = {}
        self.closed: list[ShortTrade] = []
        self.next_id = 1
        self.switch = ShortSwitch(limits)
        #: The short side's BTC reading at its last check, kept across restarts.
        self.market_on: bool | None = None
        self._owner: dict[str, str] = {}
        self._asked: set[str] = set()
        self.on_closed: Callable[[ShortTrade], None] | None = None
        #: `(trade, price)` after the partial is closed at its level; a book exit posts its own.
        self.on_partial: Callable[[ShortTrade, float], None] | None = None
        #: `(trade, kind)` as `Calls.on_news`: `added`, `trailing`, `refused` or `expired`.
        self.on_news: Callable[[ShortTrade, str], None] | None = None
        #: A halt held by another book this one answers to; the reason, or empty.
        self.halted_elsewhere: Callable[[], str] = lambda: ""

    # ---- the record ----

    def key(self) -> str:
        return f"room.{self.name}s.{self.s.id}"

    def state(self) -> bytes:
        return json.dumps(
            {
                "trades": [asdict(t) for t in self.trades.values()],
                "next_id": self.next_id,
                "market_on": self.market_on,
                "switch": json.loads(self.switch.state()),
            }
        ).encode()

    def restore(self, raw: bytes | None) -> None:
        if not raw:
            return
        kept = json.loads(raw)
        self.next_id = int(kept.get("next_id") or 1)
        self.market_on = kept.get("market_on")
        self.switch.restore(json.dumps(kept.get("switch") or {}).encode())
        for row in kept.get("trades") or ():
            trade = ShortTrade(**row)
            if not trade.base:
                trade.base, settle = base_settle(trade.instrument)
                trade.settle = settle or trade.settle
            self.trades[trade.instrument] = trade
            for oid in [*trade.legs, trade.stop_id, trade.target_id, *trade.exits]:
                if oid:
                    self._owner[oid] = trade.instrument

    def save(self) -> None:
        try:
            self.s.cache.add(self.key(), self.state())
        except Exception as exc:
            self.s.log.warning(f"could not keep the {self.name}s: {exc}")

    def owns(self, client_order_id: Any) -> bool:
        return str(client_order_id) in self._owner

    def live(self, source: str | None = None) -> int:
        return sum(
            1
            for t in self.trades.values()
            if t.live and (source is None or t.source.startswith(source))
        )

    def pnl(self) -> float:
        """Closed and open P&L together, after fees."""
        return self.equity() - self.capital()

    def holds(self, base: str) -> bool:
        return any(t.live and t.base == base for t in self.trades.values())

    def now_ms(self) -> int:
        return self.s.clock.timestamp_ns() // 1_000_000

    # ---- entry ----

    def place(  # noqa: PLR0911 - one return per refusal
        self,
        call: Call,
        last: float,
        contract: Contract,
        leverage: int,
        guard: Callable[[float], Any] | None = None,
    ) -> str:
        """Enter `call`'s zone on `contract` at `leverage`, or say why not. Empty on success.
        `guard` is the perp book's `Verdict` on the whole notional, which may cap the legs."""
        r = self.rules
        iid = call.instrument_id
        if why := self.switch.blocks_entry() or self.halted_elsewhere():
            return f"halted: {why}"
        instrument = self.s.cache.instrument(iid)
        if unknown := [t.instrument for t in self.trades.values() if t.live and not t.base]:
            return f"the coin of {unknown[0]} is unknown, so one bet per coin cannot be held"
        if instrument is None:
            return "no instrument"
        if str(iid) in self.trades or self.holds(contract.base):
            return f"already {self.name} this coin"
        side = self.side
        held_by = holder(self.s.cache, iid, side)
        if held_by is not None:
            return f"{held_by} already holds or is entering it"
        tick = float(instrument.price_increment)
        stop = stop_of(call, r, tick, side)
        now = self.s.clock.timestamp_ns()
        if why := declined(self.s.cache, iid, side, self.rule, at_ns=now, stop=stop):
            return why
        if wait := cooling(self.s.cache, iid, side, now, self.s.id):
            return wait
        if side * (stop - last) >= 0:
            return f"price {last} is at or past the stop {stop}"
        edge = call.lo if side < 0 else call.hi
        if side * (last - edge * (1 + side * call.target)) >= 0:
            return f"price {last} is past the target from the zone's edge"
        legs = self._sized(instrument, legs_of(call, r, tick, side), stop, call)
        if legs is None:
            return "below the venue minimum at this budget"
        legs, share, why = self._booked(instrument, legs, guard)
        if legs is None:
            return why
        notional = sum(p * q for p, q in legs)
        risk = sum(q * (side * (p - stop) + r.cost * p) for p, q in legs)
        held = sum(t.risk for t in self.trades.values() if t.live)
        if r.max_risk and held + risk > r.max_risk * self.capital():
            return f"open risk {held + risk:.2f} over {r.max_risk:.0%} of capital"
        free = self._free(instrument)
        if free is not None and notional / leverage * 1.05 > free:
            return f"not enough free margin ({free:.2f}) for {notional / leverage:.2f}"
        trade = ShortTrade(
            id=self.next_id, instrument=str(iid), source=call.source, lo=call.lo, hi=call.hi,
            stop=stop, first_stop=stop, target_pct=call.target, added_ms=self.now_ms(),
            risk=risk, size=call.size, hour=call.hour, leverage=leverage,
            settle=contract.settle, base=contract.base, book_cap=round(share, 3),
        )  # fmt: skip
        self.next_id += 1
        tags = decision(
            self.s, rule=self.rule, side=side, stop_distance=abs(stop - legs[0][0]),
            source=call.source,
            lo=call.lo, hi=call.hi, target=call.target, size=call.size, risk=risk,
            hour=call.hour or None, leverage=leverage, margin=r.margin,
            **({"book_cap": round(share, 3)} if share else {}),
        )  # fmt: skip
        orders = [
            self.s.order_factory.limit(
                instrument_id=iid,
                order_side=self.entry_side,
                quantity=instrument.make_qty(q),
                price=instrument.make_price(p),
                time_in_force=TimeInForce.GTC,
                tags=tags,
            )
            for p, q in legs
        ]
        for order in orders:
            oid = str(order.client_order_id)
            trade.legs.append(oid)
            trade.working.append(oid)
            self._owner[oid] = str(iid)
        self.trades[str(iid)] = trade
        self.save()
        for order in orders:
            self.s.submit_order(order)
        self.s.log.info(
            f"{iid}: {self.entry_side.name} {' + '.join(f'{q} @ {p}' for p, q in legs)} "
            f"(zone {call.lo}-{call.hi}), stop {stop}, target {self._target_word(call.target)}, "
            f"{leverage}x {r.margin}, max loss {risk:.2f}"
        )
        return ""

    def _sized(
        self, instrument, parts, stop: float, call: Call
    ) -> list[tuple[float, float]] | None:
        """The zone's legs, one leg where they are too small; None when one is too small too."""
        r = self.rules
        for tried in (parts, [(parts[0][0], 1.0)]):
            eq = self.equity()
            loss = r.risk_fraction * eq * call.size
            per = sum(w * (self.side * (p - stop) + r.cost * p) for p, w in tried)
            notional = sum(w * p for p, w in tried) * loss / per
            if notional > r.max_notional * eq:
                loss *= r.max_notional * eq / notional
            legs = []
            for price, weight in tried:
                qty = self.s.quantity(instrument, loss, per / weight, price)
                if qty is None or float(qty) <= 0 or self._too_small(instrument, price, float(qty)):
                    break
                legs.append((price, float(qty)))
            else:
                return legs
        return None

    def _booked(self, instrument, legs, guard) -> tuple[Any, float, str]:
        """The legs the book's verdict allows, the share it left them (0 uncapped), or why none."""
        if guard is None:
            return legs, 0.0, ""
        meant = sum(p * q for p, q in legs)
        verdict = guard(meant)
        if verdict.refused:
            return None, 0.0, f"book: {verdict.reason}, {verdict.detail}"
        share = capped(verdict, meant)
        if not share:
            return legs, 0.0, ""
        step = float(instrument.size_increment)
        cut = [(p, floor_to(q * share, step)) for p, q in legs]
        if any(q <= 0 or self._too_small(instrument, p, q) for p, q in cut):
            cut = [(legs[0][0], floor_to(sum(q for _, q in legs) * share, step))]
        if cut[0][1] <= 0 or self._too_small(instrument, *cut[0]):
            return None, 0.0, f"book: book_thin, {verdict.detail}, under the venue minimum"
        return cut, share, ""

    @staticmethod
    def _too_small(instrument, price: float, qty: float) -> bool:
        least = float(instrument.min_quantity) if instrument.min_quantity is not None else 0.0
        notional = instrument.min_notional
        floor = notional.as_double() if notional is not None else 0.0
        return qty < least or qty * price < floor

    def _free(self, instrument) -> float | None:
        account = self.s.portfolio.account(instrument.id.venue)
        settles = getattr(instrument, "settlement_currency", None) or instrument.quote_currency
        money = account.balance_free(settles) if account is not None else None
        return money.as_double() if money is not None else None

    # ---- events ----

    def on_filled(self, event: Any) -> None:
        oid = str(event.client_order_id)
        trade = self.trades.get(self._owner.get(oid, ""))
        if trade is None:
            return
        qty, px = float(event.last_qty), float(event.last_px)
        trade.cost += float(event.commission.as_double()) if event.commission is not None else 0.0
        if oid in trade.legs:
            trade.spent += qty * px
            trade.filled += qty
            trade.held += qty
            trade.entry = trade.spent / trade.filled
            if trade.status != "open":
                trade.status, trade.opened_ms = "open", self.now_ms()
            trade.peak = self._peak(trade.peak or trade.entry, trade.entry)
            if oid in trade.working and not self._working(oid):
                trade.working.remove(oid)
                order = self.s.cache.order(ClientOrderId(oid))
                if order is not None and trade.filled > float(order.filled_qty) + 1e-12:
                    self._news(trade, "added")
            # A leg can fill in the race with a halt's cancel: it is covered, never left bare.
            if self.switch.must_flatten or self.halted_elsewhere() or trade.closing == "halt":
                self.cover_all(trade, "halt")
            else:
                self.protect(trade)
        else:
            trade.held = max(0.0, trade.held - qty)
            trade.proceeds += qty * px
            if oid == trade.stop_id:
                self._cancel(trade.target_id)
                trade.closing = trade.closing or self._stop_reason(trade)
            elif oid == trade.target_id:
                self._cancel(trade.stop_id)
                trade.closing = trade.closing or f"TARGET {self._target_word(trade.target_pct)}"
            if self._flat(trade):
                self._finish(trade)
            elif oid in trade.exits and not trade.closing:
                self.protect(trade)
        self.save()

    def on_done(self, event: Any) -> None:
        """An order cancelled, expired, rejected or denied. A refused entry counts toward the
        switch's `rejects`, a leverage the venue would not set among them."""
        oid = str(event.client_order_id)
        trade = self.trades.get(self._owner.get(oid, ""))
        if trade is None:
            return
        ours = oid in self._asked
        self._asked.discard(oid)
        reason = str(getattr(event, "reason", "") or "")
        refused = type(event).__name__ in ("OrderDenied", "OrderRejected")
        if refused and trade.working == [oid] and trade.status == "waiting" and not trade.closing:
            trade.closing = f"{'denied' if type(event).__name__ == 'OrderDenied' else 'rejected'}:"
        if not ours and oid in trade.legs and reason:
            self.s.log.warning(f"{trade.instrument}: {self.name} entry refused: {reason}")
            refusal(self.s, rule=self.rule, why=f"{self.name}_entry_refused", side=self.side,
                    reason=reason)  # fmt: skip
            for name in self.switch.on_reject(reason):
                self._tripped(name)
        elif not ours and oid in trade.exits and not self._flat(trade):
            trade.closing = ""
            self.protect(trade)
        elif (
            not ours and oid in (trade.stop_id, trade.target_id) and not trade.closing
            and not self._flat(trade)
        ):  # fmt: skip
            self.protect(trade)
        if oid in trade.working:
            trade.working.remove(oid)
            if trade.status == "waiting" and not trade.working:
                trade.status, trade.reason = "expired", trade.closing or "not filled in time"
                self._book(trade)
                refused_now = trade.reason.startswith(("denied:", "rejected:"))
                self._news(trade, "refused" if refused_now else "expired")
            elif trade.status == "open" and self._flat(trade) and not trade.working:
                self._finish(trade)
        self.save()

    # ---- protection ----

    def _qty(self, trade: ShortTrade, instrument) -> float:
        position = self._position(trade)
        held = trade.held
        if position is not None:
            held = min(held, float(position.quantity)) if held else float(position.quantity)
        # Fills summed in floats leave dust like 1.8e-15, which `make_qty` refuses as zero.
        if held < float(instrument.size_increment) / 2:
            return 0.0
        return float(instrument.make_qty(held))

    def _position(self, trade: ShortTrade):
        for p in self.s.cache.positions_open(
            instrument_id=InstrumentId.from_str(trade.instrument), strategy_id=self.s.id
        ):
            return p
        return None

    def protect(self, trade: ShortTrade) -> None:
        """One stop and one target over the whole position, replacing what was there."""
        instrument = self.s.cache.instrument(InstrumentId.from_str(trade.instrument))
        qty = self._qty(trade, instrument)
        self._cancel(trade.stop_id)
        self._cancel(trade.target_id)
        trade.stop_id = trade.target_id = ""
        if qty <= 0:
            return
        tick = float(instrument.price_increment)
        far = trade.entry * (1 + self.side * trade.target_pct)
        trade.target = floor_to(far, tick) if self.side < 0 else ceil_to(far, tick)
        stop = self.s.order_factory.stop_market(
            instrument_id=instrument.id,
            order_side=self.exit_side,
            quantity=instrument.make_qty(qty),
            trigger_price=instrument.make_price(trade.stop),
            trigger_type=TriggerType[self.rules.stop_trigger],
            time_in_force=TimeInForce.GTC,
            reduce_only=True,
        )
        target = self.s.order_factory.limit(
            instrument_id=instrument.id,
            order_side=self.exit_side,
            quantity=instrument.make_qty(qty),
            price=instrument.make_price(trade.target),
            time_in_force=TimeInForce.GTC,
            reduce_only=True,
        )
        for order in (stop, target):
            self._owner[str(order.client_order_id)] = trade.instrument
            self.s.submit_order(order)
        trade.stop_id, trade.target_id = str(stop.client_order_id), str(target.client_order_id)

    def _working(self, oid: str) -> bool:
        order = self.s.cache.order(ClientOrderId(oid)) if oid else None
        return order is not None and order.is_open

    def _cancel(self, oid: str) -> None:
        order = self.s.cache.order(ClientOrderId(oid)) if oid else None
        if order is not None and order.is_open:
            self._asked.add(oid)
            self.s.cancel_order(order)

    # ---- management, once per bar of the managing clock ----

    def manage(self, instrument_id: InstrumentId, low: float, close: float) -> None:
        """`low` is the bar's best price for the trade: its low for a short, high for a long."""
        trade = self.trades.get(str(instrument_id))
        if trade is None or not trade.live or trade.closing:
            return
        now = self.now_ms()
        r = self.rules
        if trade.working and now - trade.added_ms >= r.fill_hours * HOUR_MS:
            for oid in list(trade.working):
                self._cancel(oid)
            if trade.status == "waiting":
                trade.closing = f"not filled within {r.fill_hours:g}h"
        if trade.status != "open":
            self.save()
            return
        if not trade.stop_id:
            if not any(self._working(o) for o in trade.exits):
                self.protect(trade)
            self.save()
            return
        trade.peak = self._peak(trade.peak or trade.entry, low)
        if now - trade.opened_ms >= r.max_hold_days * DAY_MS:
            self.cover_all(trade, f"max hold {r.max_hold_days:g} days")
        elif not self._partial(trade, close):
            self._trail(trade, close)
        self.save()

    def partial_now(self, trade: ShortTrade, px: float) -> bool:
        """The partial closed at market now, short of its level: a book exit."""
        done = self._partial(trade, px, early=True)
        self.save()
        return done

    def hold(self, trade: ShortTrade, want: float, until_ms: int) -> None:
        """Move the trailed stop away to `want` and keep the trail off it until `until_ms`."""
        instrument = self.s.cache.instrument(InstrumentId.from_str(trade.instrument))
        tick = float(instrument.price_increment)
        trade.hold_ms = until_ms
        want = ceil_to(want, tick) if self.side < 0 else floor_to(want, tick)
        self._move_stop(trade, instrument, want)
        self.save()

    def _partial(self, trade: ShortTrade, px: float, early: bool = False) -> bool:
        r = self.rules
        if not r.partial or trade.partial_done:
            return False
        if not early and self.side * (px - trade.entry * (1 + self.side * r.partial_at)) < 0:
            return False
        trade.partial_done = True
        instrument = self.s.cache.instrument(InstrumentId.from_str(trade.instrument))
        qty = float(instrument.make_qty(trade.held * r.partial))
        if qty <= 0 or self._too_small(instrument, px, qty):
            self.s.log.info(f"{trade.instrument}: too small to take part; kept whole")
            return False
        self._cancel(trade.stop_id)
        self._cancel(trade.target_id)
        trade.stop_id = trade.target_id = ""
        self._market_exit(trade, instrument, qty)
        self.s.log.info(f"{trade.instrument}: TOOK PROFIT on {r.partial:.0%} at {px}")
        if not early and self.on_partial is not None:
            self.on_partial(trade, px)
        return True

    def _trail(self, trade: ShortTrade, px: float) -> None:
        r = self.rules
        if self.now_ms() < trade.hold_ms:
            return
        instrument = self.s.cache.instrument(InstrumentId.from_str(trade.instrument))
        want = trailed(
            side=self.side,
            close=trade.peak,
            stop=trade.stop,
            offset=r.trail * trade.peak,
            entry=trade.entry,
            initial=trade.first_stop,
            arm=r.trail_after * trade.entry,
        )
        if want is None:
            return
        tick = float(instrument.price_increment)
        want = ceil_to(want, tick) if self.side < 0 else floor_to(want, tick)
        if self.side * (want - trade.stop * (1 + self.side * r.trail_step)) <= 0:
            return
        if self.side * (want - px) >= 0:
            self.cover_all(trade, "TRAILING STOP")
            return
        first, trade.trailing = not trade.trailing, True
        self._move_stop(trade, instrument, want)
        if first:
            self._news(trade, "trailing")

    def _news(self, trade: ShortTrade, kind: str) -> None:
        if self.on_news is not None:
            self.on_news(trade, kind)

    def _move_stop(self, trade: ShortTrade, instrument, want: float) -> None:
        trade.stop = want
        order = self.s.cache.order(ClientOrderId(trade.stop_id)) if trade.stop_id else None
        if order is not None and self._working(trade.stop_id):
            self.s.modify_order(order, trigger_price=instrument.make_price(want))
        else:
            self.protect(trade)

    def _peak(self, was: float, px: float) -> float:
        return min(was, px) if self.side < 0 else max(was, px)

    def _target_word(self, pct: float) -> str:
        return f"{'-' if self.side < 0 else '+'}{pct:.0%}"

    @staticmethod
    def _stop_reason(trade: ShortTrade) -> str:
        if trade.trailing:
            return "TRAILING STOP"
        return "BREAK-EVEN STOP" if trade.break_even else "STOP"

    # ---- the BTC reading turning against the shorts ----

    def market_turn(self, on: bool, protect: bool = True) -> list[str]:
        """Once per turn from on to off, each open trade in profit cancels its unfilled legs
        and moves its stop 0.3% past its average entry into profit; one not in profit stays.
        With `protect` off nothing moves; the trades that would have are returned."""
        was, self.market_on = self.market_on, on
        if was is None or was == on or on:
            self.save()
            return []
        kept: list[str] = []
        for trade in self.trades.values():
            if trade.status != "open" or trade.closing:
                continue
            iid = InstrumentId.from_str(trade.instrument)
            instrument = self.s.cache.instrument(iid)
            tick = float(instrument.price_increment)
            even = trade.entry * (1 + self.side * 0.003)
            want = floor_to(even, tick) if self.side < 0 else ceil_to(even, tick)
            px = price_of(self.s, iid)
            if self.side * (want - trade.stop) <= 0 or px is None or self.side * (px - want) <= 0:
                continue
            if not protect:
                kept.append(trade.instrument)
                self.s.log.info(f"{trade.instrument}: {self.name} stop kept at {trade.stop}, "
                                f"break-even {want} off")  # fmt: skip
                continue
            for oid in list(trade.working):
                self._cancel(oid)
            trade.break_even = True
            trade.stop = want
            self.s.log.info(f"{trade.instrument}: {self.name} stop to break-even {want}")
            order = self.s.cache.order(ClientOrderId(trade.stop_id)) if trade.stop_id else None
            if order is not None and self._working(trade.stop_id):
                self.s.modify_order(order, trigger_price=instrument.make_price(want))
            else:
                self.protect(trade)
        self.save()
        return kept

    def cover_all(self, trade: ShortTrade, why: str) -> None:
        """Cancel what is working and close the whole position at market."""
        instrument = self.s.cache.instrument(InstrumentId.from_str(trade.instrument))
        for oid in [*trade.working, trade.stop_id, trade.target_id]:
            self._cancel(oid)
        trade.stop_id = trade.target_id = ""
        trade.closing = why
        qty = self._qty(trade, instrument)
        if qty > 0:
            self._market_exit(trade, instrument, qty)
        elif not trade.working:
            self._finish(trade)

    def _market_exit(self, trade: ShortTrade, instrument, qty: float) -> None:
        order = self.s.order_factory.market(
            instrument_id=instrument.id,
            order_side=self.exit_side,
            quantity=instrument.make_qty(qty),
            reduce_only=True,
        )
        oid = str(order.client_order_id)
        trade.exits.append(oid)
        self._owner[oid] = trade.instrument
        self.s.submit_order(order)

    # ---- closing ----

    def _flat(self, trade: ShortTrade) -> bool:
        instrument = self.s.cache.instrument(InstrumentId.from_str(trade.instrument))
        return instrument is None or self._qty(trade, instrument) <= 0

    def _finish(self, trade: ShortTrade) -> None:
        for oid in list(trade.working):
            self._cancel(oid)
        if trade.working:
            trade.closing = trade.closing or "covered"
            return
        self._cancel(trade.stop_id)
        self._cancel(trade.target_id)
        trade.status = "closed"
        trade.reason = trade.closing or "covered on the exchange"
        trade.pnl = self.side * (trade.proceeds - trade.spent) - trade.cost
        self._book(trade)

    def closed_elsewhere(self, instrument: str, pnl: float, why: str) -> None:
        """Book an open trade another component closed, at the position's realised P&L."""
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
        self._book(trade)
        self.save()

    def _book(self, trade: ShortTrade) -> None:
        trade.closed_ms = self.now_ms()
        self.trades.pop(trade.instrument, None)
        self.closed.append(trade)
        r_mult = trade.pnl / trade.risk if trade.risk else 0.0
        self.s.log.info(
            f"{trade.instrument}: {self.name.upper()} {trade.status.upper()} ({trade.reason}), "
            f"P&L {trade.pnl:+.2f} ({r_mult:+.2f}R) [{trade.source}]"
        )
        if trade.status != "closed":
            refusal(self.s, rule=self.rule, why="unfilled", side=self.side, source=trade.source)
            return
        for name in self.switch.on_close(trade.pnl):
            self._tripped(name)
        refusal(
            self.s, rule=self.rule, why="closed", side=self.side, source=trade.source,
            symbol=trade.instrument.split(".")[0], hour=trade.hour or None, reason=trade.reason,
            pnl=trade.pnl, r=r_mult if trade.risk else None, leverage=trade.leverage,
        )  # fmt: skip
        if self.on_closed is not None:
            self.on_closed(trade)

    # ---- the side's own equity, and its switch ----

    def capital(self) -> float:
        return self.switch.limits.capital

    def _open(self, trade: ShortTrade) -> float:
        px = price_of(self.s, InstrumentId.from_str(trade.instrument)) or trade.entry
        return self.side * (trade.proceeds + px * trade.held - trade.spent) - trade.cost

    def open_pnl(self) -> float:
        return sum(self._open(t) for t in self.trades.values() if t.status == "open")

    def open_r(self) -> float:
        return sum(
            self._open(t) / t.risk for t in self.trades.values() if t.status == "open" and t.risk
        )

    def equity(self) -> float:
        return self.switch.equity(self.open_pnl())

    def _tripped(self, name: str) -> None:
        action, reset = SHORT_TRIPS[name]
        self.s.log.error(
            f"{self.rule} {self.name} switch {name}: {self.switch.tripped[name]} - {action}, "
            f"resets {reset}"
        )
        refusal(self.s, rule=self.rule, why=f"{self.name}_halt_{name}", side=self.side,
                detail=self.switch.tripped[name])  # fmt: skip
        sig.publish(self.s, trip_alert(
            str(self.s.config.instrument_id), self.name.replace("_", " ") + "s",
            trip_reading(name, self.switch.tripped[name], self.switch.rejected),
            action, reset,
        ))  # fmt: skip

    def check_switch(self) -> None:
        """Mark the switch; while a flattening trip holds, close every position not already
        closing, and cancel unfilled entries."""
        fired = self.switch.on_mark(self.open_pnl(), self.open_r(), self.now_ms())
        for name in fired:
            self._tripped(name)
        if fired:
            self.save()
        if self.switch.must_flatten:
            self.flatten("halt")

    def flatten(self, why: str) -> None:
        """Close every position not already closing, and cancel unfilled entries."""
        for trade in list(self.trades.values()):
            if trade.status == "waiting":
                for oid in list(trade.working):
                    self._cancel(oid)
                trade.closing = why
            elif trade.live and not any(self._working(o) for o in trade.exits):
                self.cover_all(trade, why)
        self.save()

    def reconcile(self) -> None:
        """After a restart: cancel this strategy's perp orders no record holds, protect any
        trade whose stop is gone, and adopt a position on this side under a stop at the rule's
        distance from its entry."""
        for order in self.s.cache.orders_open(strategy_id=self.s.id):
            mine = is_perp(order.instrument_id)
            known = any(m.owns(order.client_order_id) for m in (self, *self.peers))
            if mine and not known:
                self.s.log.warning(f"cancelling {order.client_order_id}: in no perp record")
                self.s.cancel_order(order)
        want = PositionSide.SHORT if self.side < 0 else PositionSide.LONG
        for position in self.s.cache.positions_open(strategy_id=self.s.id):
            if not is_perp(position.instrument_id) or position.side != want:
                continue
            trade = self.trades.get(str(position.instrument_id)) or self._adopt(position)
            if trade.status == "open" and not self._working(trade.stop_id):
                if self.switch.must_flatten or self.halted_elsewhere():
                    self.cover_all(trade, "halt")
                elif not any(self._working(o) for o in trade.exits):
                    self.protect(trade)
        self.save()

    def _adopt(self, position: Any) -> ShortTrade:
        entry = float(position.avg_px_open)
        held = float(position.quantity)
        stop = entry * (1 - self.side * self.rules.stop_past)
        opened = int(position.ts_opened) // 1_000_000
        base, settle = base_settle(
            str(position.instrument_id), self.s.cache.instrument(position.instrument_id)
        )
        trade = ShortTrade(
            id=self.next_id, instrument=str(position.instrument_id), source="adopted",
            lo=entry, hi=entry, stop=stop, first_stop=stop, target_pct=0.15, added_ms=opened,
            status="open", opened_ms=opened, filled=held, spent=entry * held, held=held,
            entry=entry, peak=entry, risk=held * abs(stop - entry), base=base,
            settle=settle or "USDT",
        )  # fmt: skip
        self.next_id += 1
        self.trades[trade.instrument] = trade
        self.s.log.warning(
            f"{trade.instrument}: adopted {self.name} {held} at {entry}, not recorded"
        )
        return trade
