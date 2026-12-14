"""Buys a Deriv fixed-payout contract only when its quote is below closed-form fair value.

Fair value is exact only where the index is a driftless GBM at its stated volatility
(`_deriv_fair.GBM_INDICES`); every other index is refused. Each quote is logged with
fair and gap, so the house margin is recorded even when nothing trades.
"""

from __future__ import annotations

from collections import Counter, OrderedDict, deque
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import QuoteTick, TradeTick
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Quantity
from nautilus_trader.trading.strategy import Strategy

from .._record import guarded
from ._deriv_fair import GBM_INDICES, absolute, fair

NS = 1_000_000_000
#: Spots kept for pairing: a polled quote can arrive after the next tick.
SPOT_HISTORY = 64


class DerivBinaryConfig(StrategyConfig, frozen=True):
    """Prices are per unit of payout, 0..1."""

    #: The Deriv underlying, e.g. `R_75.DERIV`. Every fixed-payout contract the
    #: venue lists on it (`info["underlying"]`) is priced.
    instrument_id: InstrumentId
    #: Stake per contract, in account currency; it is also the most a contract loses.
    trade_size: Decimal = Decimal("1")
    #: Buy only when quote <= fair - margin. A distance: 0.02 wants two points under fair.
    margin: float = 0.02
    #: Contracts open or being bought at once, from the cache: a refused buy frees its slot.
    max_open: int = 1
    #: A quote whose spot is older than this is a stale feed and is not priced.
    stale_seconds: float = 10.0
    buy_contracts: bool = False


class DerivBinary(Strategy):
    """Prices each contract quote at the tick it was quoted on; buys one below fair by `margin`."""

    def __init__(self, config: DerivBinaryConfig) -> None:
        super().__init__(config)
        self.contracts: dict[InstrumentId, Instrument] = {}
        self.counts: Counter[str] = Counter()
        self.seen: deque[tuple[str, str, float, float, float, float]] = deque(maxlen=100_000)
        self.spots: OrderedDict[int, float] = OrderedDict()
        self.pending: dict[InstrumentId, QuoteTick] = {}

    def on_start(self) -> None:
        underlying = self.config.instrument_id
        self.contracts = {
            i.id: i
            for i in self.cache.instruments(venue=underlying.venue)
            if (i.info or {}).get("underlying") == underlying.symbol.value
            and (i.info or {}).get("fixed_payout")
        }
        if not self.contracts:
            self.log.warning(f"No fixed-payout contracts listed on {underlying}; nothing to price")
        self.subscribe_trade_ticks(underlying)
        for instrument_id in self.contracts:
            self.subscribe_quote_ticks(instrument_id)

    @guarded
    def on_trade_tick(self, tick: TradeTick) -> None:
        if tick.instrument_id == self.config.instrument_id:
            self.spots[tick.ts_event] = float(tick.price)
            while len(self.spots) > SPOT_HISTORY:
                self.spots.popitem(last=False)
            self.price_pending()

    @guarded
    def on_quote_tick(self, tick: QuoteTick) -> None:
        if tick.instrument_id in self.contracts:
            self.pending[tick.instrument_id] = tick
            self.price_pending()

    def price_pending(self) -> None:
        """A quote is priced at the spot of the tick it was quoted on, never a neighbour's."""
        if not self.spots:
            return
        latest = next(reversed(self.spots))
        for instrument_id, quote in list(self.pending.items()):
            spot = self.spots.get(quote.ts_event)
            if spot is None and latest < quote.ts_event:
                continue
            del self.pending[instrument_id]
            if spot is None:
                self.counts["no_spot"] += 1
                continue
            self.price(self.contracts[instrument_id], quote, spot)

    def price(self, contract: Instrument, quote: QuoteTick, spot: float) -> None:
        cfg = self.config
        info = contract.info
        stated = GBM_INDICES.get(info["underlying"])
        if stated is None:
            self.counts["not_gbm"] += 1
            return
        now = self.clock.timestamp_ns()
        if now - quote.ts_event > cfg.stale_seconds * NS:
            self.counts["stale"] += 1
            return
        sigma, tick = stated
        seconds = float(info["seconds"])
        try:
            value = fair(
                info["contract_type"],
                spot,
                sigma,
                seconds,
                absolute(spot, info.get("barrier")),
                absolute(spot, info.get("barrier2")),
                tick_seconds=tick,
            )
        except ValueError:
            self.counts["no_closed_form"] += 1
            return
        ask = float(quote.ask_price)
        gap = ask - value
        self.seen.append((info["underlying"], info["contract_type"], seconds, ask, value, gap))
        self.counts["priced"] += 1
        self.log.info(
            f"{contract.id} quote {ask:.4f} fair {value:.4f} gap {gap:+.4f}",
        )
        if gap > -cfg.margin:
            self.counts["above_fair"] += 1
            return
        self.counts["below_fair"] += 1
        if cfg.buy_contracts:
            self.buy(contract, value)

    def open_now(self) -> int:
        """Contracts held or being bought, as the cache has them after fills and refusals."""
        held = self.cache.positions_open(strategy_id=self.id)
        buying = [
            o
            for o in self.cache.orders_open(strategy_id=self.id)
            + self.cache.orders_inflight(strategy_id=self.id)
            if o.side == OrderSide.BUY
        ]
        return len(held) + len({o.client_order_id for o in buying})

    def buy(self, contract: Instrument, value: float) -> None:
        """A stake in quote quantity; the venue refuses a quote that moved above `max_price`."""
        cfg = self.config
        if self.open_now() >= cfg.max_open:
            self.counts["capped"] += 1
            return
        order = self.order_factory.market(
            contract.id,
            OrderSide.BUY,
            Quantity(cfg.trade_size, 2),
            quote_quantity=True,
        )
        self.submit_order(order, params={"max_price": round(value - cfg.margin, 4)})
        self.counts["bought"] += 1

    def on_stop(self) -> None:
        self.log.info(f"quotes: {dict(self.counts)}")
