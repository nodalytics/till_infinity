"""`graph_arb`: cycles through the configured spot books, taken as IOC takers from inventory.

The graph is searched at most once per `search_ms`, and only after a book moved. The best
cycle through a home asset is sized on visible depth, admitted by `risk/arb/limits.Risk`,
and its legs sent together; what a short leg leaves is traded back home at market.
"""

from __future__ import annotations

import contextlib
import math
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import OrderBookDeltas
from nautilus_trader.model.enums import BookType, OrderSide, TimeInForce
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId
from nautilus_trader.model.instruments import CurrencyPair
from nautilus_trader.trading.strategy import Strategy

from ...risk.arb.limits import Limits, Risk, parse_bands
from .._record import guarded, refusal
from ..mm._quoting import depth
from . import _execute as ex
from . import _graph as gr

RULE = "graph_arb"
TIMER = "graph-arb-search"
DEADLINE = "graph-arb-deadline"


class GraphArbConfig(StrategyConfig, frozen=True):
    #: The desk's anchor, supplied by the node; the desk trades `markets`, not this.
    instrument_id: InstrumentId
    #: Instrument ids of the spot books in the graph, on any venue this node carries.
    markets: tuple[str, ...] = ()
    #: Assets a cycle starts and ends in and residuals return to, counted at par.
    homes: tuple[str, ...] = ("USDT",)
    #: Most legs a cycle may have; 0 searches without a cap.
    max_legs: int = 3
    #: Net edge after taker fees a cycle must clear, at its sized amount.
    min_edge: float = 0.0005
    #: Off sends nothing and records each cycle it would have sent.
    fire: bool = False
    #: `VENUE=fraction` taker fees; a venue not named uses the instrument's own.
    fees: tuple[str, ...] = ()
    #: Join the same asset across venues, so a cycle may close on inventory held on both.
    link_venues: bool = True
    #: Assets never joined across venues: a ticker two tokens share, or closed transfers.
    unlinked: tuple[str, ...] = ()
    #: Smallest amount of the home asset sized.
    min_notional: float = 6.0
    #: Searches at most this often; 0 searches on every book update.
    search_ms: int = 50
    book_depth: int = 10
    #: Limit offset for an unwind past the touch, so the IOC still meets a moved book.
    unwind_slip: float = 0.002
    max_cycle_notional: float = 50.0
    max_open_legs: int = 6
    unwind_deadline_ms: int = 2_000
    #: A leg still unacknowledged this long after it was sent halts the family.
    inflight_halt_ms: int = 10_000
    stale_ms: int = 500
    max_consecutive_losses: int = 3
    max_slippage: float = 0.003
    max_edge: float = 0.02
    daily_loss: float = 10.0
    latency_budget_ms: int = 300
    #: `NODE=low:high`, e.g. `USDT@BINANCE=20:200`.
    bands: str = ""


@dataclass(slots=True)
class Attempt:
    """One cycle in flight: what was sent, what came back, and the unwind it needed."""

    sized: gr.Sized
    sent: list[ex.Order]
    ids: dict[str, int] = field(default_factory=dict)
    done: dict[int, ex.Done] = field(default_factory=dict)
    open: set[str] = field(default_factory=set)
    at_ns: int = 0
    unwinding: bool = False
    halted: bool = False
    extra: dict[str, float] = field(default_factory=dict)


class GraphArb(Strategy):
    def __init__(self, config: GraphArbConfig) -> None:
        super().__init__(config)
        cfg = config
        self.limits = Limits(
            max_cycle_notional=cfg.max_cycle_notional,
            max_open_legs=cfg.max_open_legs,
            unwind_deadline_ms=cfg.unwind_deadline_ms,
            stale_ms=cfg.stale_ms,
            max_consecutive_losses=cfg.max_consecutive_losses,
            max_slippage=cfg.max_slippage,
            max_edge=cfg.max_edge,
            daily_loss=cfg.daily_loss,
            latency_budget_ms=cfg.latency_budget_ms,
            bands=parse_bands(cfg.bands),
        )
        self.risk = Risk(self.limits)
        self.graph: gr.Graph | None = None
        self.by_id: dict[str, Any] = {}
        self.homes: list[str] = []
        self.dirty = False
        self.attempt: Attempt | None = None
        self.sent_ns: dict[str, int] = {}
        self.rtt_ms: float | None = None
        self.feed_ms: float | None = None
        self.restored = False
        self.settled: list[float] = []
        #: Every leg ever sent, so a fill after its cycle settled is still booked.
        self.legs: dict[str, ex.Order] = {}
        self.seen: dict[tuple[str, ...], int] = {}
        self.searches = 0
        self.found = 0

    def _key(self) -> str:
        return f"arb:{self.id}:risk"

    def _fee(self, instrument: Any) -> float:
        venue = instrument.id.venue.value
        for item in self.config.fees:
            name, _, value = item.partition("=")
            if name.strip().upper() == venue.upper():
                return float(value)
        return float(instrument.taker_fee)

    def _market(self, instrument: Any) -> gr.Market:
        venue = instrument.id.venue.value
        min_notional = getattr(instrument, "min_notional", None)
        min_qty = getattr(instrument, "min_quantity", None)
        return gr.Market(
            id=str(instrument.id),
            base=gr.node(instrument.base_currency.code, venue),
            quote=gr.node(instrument.quote_currency.code, venue),
            fee=self._fee(instrument),
            step=float(instrument.size_increment),
            min_qty=float(min_qty) if min_qty is not None else 0.0,
            min_notional=float(min_notional.as_double()) if min_notional is not None else 0.0,
        )

    def on_start(self) -> None:
        cfg = self.config
        self.risk.restore(self.cache.get(self._key()))
        self.restored = True
        markets = []
        for name in cfg.markets:
            instrument = self.cache.instrument(InstrumentId.from_str(name))
            if instrument is None:
                self.log.error(f"no instrument {name}; left out of the graph")
                continue
            if not isinstance(instrument, CurrencyPair):
                self.log.warning(f"{name} is not a spot pair; left out of the graph")
                continue
            self.by_id[str(instrument.id)] = instrument
            markets.append(self._market(instrument))
        if len(markets) < 2:
            self.log.error(f"{len(markets)} usable markets; a cycle needs two. Not searching")
            self.stop()
            return
        nodes = {m.base for m in markets} | {m.quote for m in markets}
        links = tuple(
            k for k in gr.links_between(nodes) if gr.asset_of(k.a) not in set(cfg.unlinked)
        )
        if not cfg.link_venues:
            links = ()
        self.graph = gr.Graph(tuple(markets), links)
        self.homes = ex.homes_on(nodes, cfg.homes)
        for iid in self.by_id.values():
            self.subscribe_order_book_deltas(
                iid.id, book_type=BookType.L2_MBP, depth=depth(iid.id, cfg.book_depth)
            )
        if cfg.search_ms > 0:
            self.clock.set_timer(TIMER, timedelta(milliseconds=cfg.search_ms), callback=self._tick)
        self.clock.set_timer(DEADLINE, timedelta(milliseconds=100), callback=self._deadline)
        self.log.info(
            f"graph of {len(markets)} markets, {len(nodes)} nodes, {len(links)} links; "
            f"homes {self.homes}; fire={cfg.fire}"
        )

    def on_stop(self) -> None:
        if self.restored:
            self.cache.add(self._key(), self.risk.state())

    @guarded
    def on_order_book_deltas(self, deltas: OrderBookDeltas) -> None:
        self.dirty = True
        lag = (deltas.ts_init - deltas.ts_event) / 1e6
        self.feed_ms = lag if self.feed_ms is None else 0.95 * self.feed_ms + 0.05 * lag
        if self.config.search_ms <= 0:
            self._tick(None)

    def working(self) -> int:
        """This desk's orders working or in flight at the venue."""
        return len(self.cache.orders_open(strategy_id=self.id)) + len(
            self.cache.orders_inflight(strategy_id=self.id)
        )

    def _books(self) -> dict[str, gr.Book]:
        out = {}
        n = self.config.book_depth
        for name in self.by_id:
            book = self.cache.order_book(InstrumentId.from_str(name))
            if book is None:
                continue
            bids = tuple((lv.price.as_double(), lv.size()) for lv in book.bids()[:n])
            asks = tuple((lv.price.as_double(), lv.size()) for lv in book.asks()[:n])
            out[name] = gr.Book(bids, asks, book.ts_last // 1_000_000)
        return out

    def holdings(self) -> dict[str, float]:
        """Free balance of every node's asset on its venue's account."""
        out: dict[str, float] = {}
        if self.graph is None:
            return out
        for name in self.graph.nodes():
            asset, _, venue = name.partition("@")
            account = self.portfolio.account(venue=_venue(venue))
            if account is None:
                continue
            currency = _currency(asset)
            free = account.balance_free(currency) if currency is not None else None
            out[name] = float(free.as_double()) if free is not None else 0.0
        return out

    def _deadline(self, _event: Any) -> None:
        if self.attempt is not None:
            self._check_deadline()

    def _tick(self, _event: Any) -> None:
        if self.attempt is not None or not self.dirty or self.graph is None:
            return
        self.dirty = False
        self.search()

    def search(self) -> None:
        cfg = self.config
        now_ms = self.clock.timestamp_ns() // 1_000_000
        books = self._books()
        self.searches += 1
        found = gr.cycles(
            self.graph,
            books,
            self.homes,
            max_legs=cfg.max_legs,
            now_ms=now_ms,
            stale_ms=self.limits.stale_ms,
            min_log=math.log1p(cfg.min_edge),
        )
        for raw in found:
            cycle = gr.rotate_to(raw, self.homes)
            if cycle.start not in self.homes:
                continue
            have = self.holdings()
            latency, probe = ex.latency_gate(self.rtt_ms, self.feed_ms)
            cap = min(self.limits.max_cycle_notional, have.get(cycle.start, 0.0))
            if probe:
                cap = min(cap, cfg.min_notional)
            sized = gr.size(cycle, books, cap, cfg.min_edge, floor=cfg.min_notional)
            if sized is None:
                continue
            self.found += 1
            why = self.risk.admit(
                now_ms=now_ms,
                notional=sized.amount,
                edge=sized.edge,
                book_ages_ms={
                    f.step.market.id: now_ms - books[f.step.market.id].at_ms
                    for f in sized.fills
                    if f.step.market is not None
                },
                legs=sized.cycle.legs,
                open_legs=self.working(),
                holdings=have,
                spend=ex.spend(sized),
                change=ex.planned(sized),
                latency_ms=latency,
                unwindable=ex.unwindable(sized, self.graph.markets, self.homes),
            )
            self._record(sized, why)
            if why or not cfg.fire:
                continue
            self._send(sized)
            return

    def _record(self, sized: gr.Sized, why: str) -> None:
        key = sized.cycle.key()
        now = self.clock.timestamp_ns()
        if now - self.seen.get(key, 0) < 10_000_000_000:
            return
        self.seen[key] = now
        line = (
            f"cycle {' > '.join(key)}: {sized.edge:+.4%} on {sized.amount:.4g} "
            f"{gr.asset_of(sized.cycle.start)} ({sized.profit:+.4g})"
        )
        if why or not self.config.fire:
            self.log.info(f"{line}; not sent: {why or 'fire is off'}")
            refusal(self, rule=RULE, why=why or "fire is off", edge=sized.edge, size=sized.amount)
        else:
            self.log.info(f"{line}; sent")

    def _send(self, sized: gr.Sized) -> None:
        sent = ex.orders(sized)
        attempt = Attempt(sized, sent, at_ns=self.clock.timestamp_ns())
        self.attempt = attempt
        for leg in sent:
            self._submit(leg, attempt)

    def _submit(self, leg: ex.Order, attempt: Attempt) -> None:
        instrument = self.by_id[leg.market.id]
        order = self.order_factory.limit(
            instrument_id=instrument.id,
            order_side=OrderSide.BUY if leg.buy else OrderSide.SELL,
            quantity=instrument.make_qty(leg.qty),
            price=instrument.make_price(leg.limit),
            time_in_force=TimeInForce.IOC,
        )
        cid = str(order.client_order_id)
        attempt.ids[cid] = leg.leg
        attempt.open.add(cid)
        self.legs[cid] = leg
        self.sent_ns[cid] = self.clock.timestamp_ns()
        self.submit_order(order)

    def _rtt(self, cid: str, ts_ns: int) -> None:
        sent = self.sent_ns.pop(cid, None)
        if sent is None:
            return
        ms = max(0.0, (ts_ns - sent) / 1e6)
        self.rtt_ms = ms if self.rtt_ms is None else 0.8 * self.rtt_ms + 0.2 * ms

    @guarded
    def on_order_accepted(self, event: Any) -> None:
        self._rtt(str(event.client_order_id), event.ts_event)

    @guarded
    def on_order_filled(self, event: Any) -> None:
        cid = str(event.client_order_id)
        self._rtt(cid, event.ts_event)
        a = self.attempt
        if a is None or cid not in a.ids:
            self._late(cid, event)
            return
        leg = a.ids[cid]
        before = a.done.get(leg, ex.Done())
        qty = float(event.last_qty)
        px = float(event.last_px)
        total = before.qty + qty
        avg = (before.qty * before.price + qty * px) / total if total > 0 else 0.0
        a.done[leg] = ex.Done(total, avg)
        order = self.cache.order(event.client_order_id)
        if order is None or order.is_closed:
            self._closed(cid)

    def _late(self, cid: str, event: Any) -> None:
        """A fill for a leg whose cycle already settled: booked, and the family halted, since
        what it moved is a residual nothing is managing."""
        sent = self.legs.get(cid)
        if sent is None:
            return
        done = {sent.leg: ex.Done(float(event.last_qty), float(event.last_px))}
        moved = ex.realised([sent], done)
        now_ms = self.clock.timestamp_ns() // 1_000_000
        why = self.risk.halt(f"a fill after its cycle settled moved {moved}")
        marked = ex.close_out(moved, self.graph.markets, self.homes, self._books())
        day = self.risk.book(now_ms=now_ms, pnl=marked.pnl)
        self._halted("; ".join(r for r in (why, day) if r))

    def _halted(self, why: str) -> None:
        """Log and record a halt the moment it is set, and persist the state with it."""
        if why:
            self.log.error(f"graph_arb halted: {why} (in force: {self.risk.reason})")
            refusal(self, rule=RULE, why=f"halted: {self.risk.reason}")
        self.cache.add(self._key(), self.risk.state())

    @guarded
    def on_order_canceled(self, event: Any) -> None:
        self._closed(str(event.client_order_id))

    @guarded
    def on_order_expired(self, event: Any) -> None:
        self._closed(str(event.client_order_id))

    @guarded
    def on_order_rejected(self, event: Any) -> None:
        self._rtt(str(event.client_order_id), event.ts_event)
        self._closed(str(event.client_order_id))

    @guarded
    def on_order_denied(self, event: Any) -> None:
        self._closed(str(event.client_order_id))

    def _closed(self, cid: str) -> None:
        a = self.attempt
        if a is None or cid not in a.open:
            return
        a.open.discard(cid)
        if not a.open:
            self._settle_or_unwind()

    def _check_deadline(self) -> None:
        a = self.attempt
        if a is None or not a.open:
            return
        age_ms = (self.clock.timestamp_ns() - a.at_ns) / 1e6
        if age_ms < self.limits.unwind_deadline_ms:
            return
        for cid in list(a.open):
            order = self.cache.order(ClientOrderId(cid))
            state = ex.leg_state(order)
            if state == "closed":
                a.open.discard(cid)
            elif state == "open":
                self.log.warning(f"leg {cid} working after {age_ms:.0f} ms; cancelling")
                self.cancel_order(order)
            elif state == "inflight":
                # A client that cannot query (the backtest venue) leaves it to the halt limit.
                with contextlib.suppress(NotImplementedError):
                    self.query_order(order)
        if not a.open:
            self._settle_or_unwind()
        elif age_ms >= self.config.inflight_halt_ms and not a.halted:
            a.halted = True
            self._halted(self.risk.halt(f"{len(a.open)} leg(s) unresolved after {age_ms:.0f} ms"))

    def _settle_or_unwind(self) -> None:
        a = self.attempt
        if a is None:
            return
        if not a.unwinding:
            got = ex.realised(a.sent, a.done)
            left = ex.residual(ex.planned(a.sized), got)
            orders, stuck = ex.unwind(
                left, self.graph.markets, self.homes, self._books(), self.config.unwind_slip
            )
            for line in stuck:
                self.log.warning(f"residual not unwound: {line}")
            if orders:
                a.unwinding = True
                base = len(a.sent)
                unwinds = [
                    ex.Order(o.market, o.buy, o.qty, o.limit, base + i)
                    for i, o in enumerate(orders)
                ]
                a.sent.extend(unwinds)
                a.at_ns = self.clock.timestamp_ns()
                self.log.warning(f"unwinding {len(unwinds)} residual(s): {left}")
                for o in unwinds:
                    self._submit(o, a)
                return
        got = ex.realised(a.sent, a.done)
        # Every node's change, not only the residual against the plan: the step rounding
        # leaves planned dust too, and the sized edge counted it.
        out = ex.close_out(got, self.graph.markets, self.homes, self._books())
        pnl = out.pnl
        self.settled.append(pnl)
        realised_edge = pnl / a.sized.amount if a.sized.amount > 0 else 0.0
        halt = self.risk.settle(
            now_ms=self.clock.timestamp_ns() // 1_000_000,
            pnl=pnl,
            expected_edge=a.sized.edge,
            realised_edge=realised_edge,
        )
        self.log.info(
            f"cycle done: {pnl:+.6g} home ({realised_edge:+.4%} against "
            f"{a.sized.edge:+.4%} sent){'; unwound' if a.unwinding else ''}"
        )
        if out.left or out.unpriced:
            left = self.risk.halt(
                f"residual after the unwind: {', '.join(out.left + out.unpriced)}"
            )
            halt = "; ".join(r for r in (left, halt) if r)
        self._halted(halt)
        self.attempt = None


def _venue(name: str) -> Any:
    from nautilus_trader.model.identifiers import Venue

    return Venue(name)


def _currency(code: str) -> Any:
    from nautilus_trader.model.objects import Currency

    try:
        return Currency.from_str(code)
    except Exception:
        return None
