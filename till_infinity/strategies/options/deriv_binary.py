"""Buys a Deriv fixed-payout contract only when its quote is below closed-form fair value.

Fair value is exact only where the index is a driftless GBM at its stated volatility
(`_deriv_fair.GBM_INDICES`); every other index is refused. Each proposal is logged
with quote, fair and gap, so the house margin is recorded even when nothing trades.
"""

from __future__ import annotations

from collections import Counter, deque
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.core.data import Data
from nautilus_trader.model.data import DataType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import ClientId, InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.trading.strategy import Strategy

from .._record import guarded
from ._deriv_fair import GBM_INDICES, absolute, fair

NS = 1_000_000_000


class DerivProposal(Data):
    """One streamed `proposal` reply. `ask_price` buys `payout`; barriers as Deriv sent them.

    A venue publishes it wrapped in `CustomData(DataType(DerivProposal), ...)`; bare, the
    data engine drops it as an unrecognised type.
    """

    def __init__(
        self,
        proposal_id: str,
        underlying: str,
        contract_type: str,
        seconds: float,
        ask_price: float,
        payout: float,
        spot: float,
        ts_event: int,
        ts_init: int,
        barrier: str | None = None,
        barrier2: str | None = None,
    ) -> None:
        self.proposal_id = proposal_id
        self.underlying = underlying
        self.contract_type = contract_type
        self.seconds = seconds
        self.ask_price = ask_price
        self.payout = payout
        self.spot = spot
        self.barrier = barrier
        self.barrier2 = barrier2
        self._ts_event = ts_event
        self._ts_init = ts_init

    @property
    def ts_event(self) -> int:
        return self._ts_event

    @property
    def ts_init(self) -> int:
        return self._ts_init


class DerivBinaryConfig(StrategyConfig, frozen=True):
    """Prices are per unit of payout, 0..1."""

    #: The Deriv underlying this desk trades, e.g. `R_75.DERIV`.
    instrument_id: InstrumentId
    #: Deriv symbols whose proposals this desk prices, e.g. ("R_75",). Others are ignored.
    underlyings: tuple[str, ...]
    #: Stake per contract, in account currency; it is also the most a contract loses.
    trade_size: Decimal = Decimal("1")
    #: Buy only when quote <= fair - margin. A distance: 0.02 wants two points under fair.
    margin: float = 0.02
    #: Contracts allowed open at once.
    max_open: int = 1
    #: A proposal whose spot is older than this is a stale feed and is not priced.
    stale_seconds: float = 10.0
    client_id: str = "DERIV"
    buy_contracts: bool = False


class DerivBinary(Strategy):
    """Prices every proposal; buys the rare one quoted below fair by `margin`."""

    def __init__(self, config: DerivBinaryConfig) -> None:
        super().__init__(config)
        self.instrument: Instrument | None = None
        self.counts: Counter[str] = Counter()
        self.seen: deque[tuple[str, str, float, float, float, float]] = deque(maxlen=100_000)
        self.open_until: list[int] = []

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        self.subscribe_data(DataType(DerivProposal), client_id=ClientId(self.config.client_id))

    @guarded
    def on_data(self, data: Data) -> None:
        if isinstance(data, DerivProposal):
            self.price(data)

    def price(self, p: DerivProposal) -> None:
        cfg = self.config
        if p.underlying not in cfg.underlyings:
            return
        stated = GBM_INDICES.get(p.underlying)
        if stated is None:
            self.counts["not_gbm"] += 1
            return
        now = self.clock.timestamp_ns()
        if now - p.ts_event > cfg.stale_seconds * NS:
            self.counts["stale"] += 1
            return
        if p.payout <= 0:
            return
        sigma, tick = stated
        try:
            value = fair(
                p.contract_type,
                p.spot,
                sigma,
                p.seconds,
                absolute(p.spot, p.barrier),
                absolute(p.spot, p.barrier2),
                tick_seconds=tick,
            )
        except ValueError:
            self.counts["no_closed_form"] += 1
            return
        quote = p.ask_price / p.payout
        gap = quote - value
        self.seen.append((p.underlying, p.contract_type, p.seconds, quote, value, gap))
        self.counts["priced"] += 1
        self.log.info(
            f"{p.underlying} {p.contract_type} {p.seconds:.0f}s {p.barrier or ''} "
            f"quote {quote:.4f} fair {value:.4f} gap {gap:+.4f}"
        )
        if gap > -cfg.margin:
            self.counts["above_fair"] += 1
            return
        self.counts["below_fair"] += 1
        if cfg.buy_contracts:
            self.buy(p, now)

    def buy(self, p: DerivProposal, now: int) -> None:
        cfg = self.config
        self.open_until = [t for t in self.open_until if t > now]
        if len(self.open_until) >= cfg.max_open:
            self.counts["capped"] += 1
            return
        if self.instrument is None:
            return
        qty = self.instrument.make_qty(float(cfg.trade_size))
        order = self.order_factory.market(cfg.instrument_id, OrderSide.BUY, qty)
        self.submit_order(order, params={"proposal_id": p.proposal_id, "price": p.ask_price})
        self.open_until.append(now + int(p.seconds * NS))
        self.counts["bought"] += 1

    def on_stop(self) -> None:
        self.log.info(f"proposals: {dict(self.counts)}")
