"""Buys a Deriv fixed-payout contract below closed-form fair value, and sells one back above it.

Fair value is exact on the Volatility indices, driftless GBMs at their stated
volatility, and on the step indices, a fixed step each second (`_deriv_fair`); every
other index is refused. Both directions are separate contracts: list the CALL and the
PUT to trade up and down. Every quote and every
sell-back price is logged with its gap to fair, so the house margin is recorded on
both sides even when nothing trades.
"""

from __future__ import annotations

import math
from collections import Counter, OrderedDict, deque
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import QuoteTick, TradeTick
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import OrderDenied, OrderRejected
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId, PositionId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Quantity
from nautilus_trader.trading.strategy import Strategy

from .._record import guarded
from ._deriv_fair import YEAR_S, absolute, fair, value_of

NS = 1_000_000_000
#: Where the Deriv venue publishes each held contract's live value. A string, so the
#: rule reads it without importing the venue.
CONTRACT_TOPIC = "deriv.contract"
SIZINGS = ("fixed", "kelly")
#: Which way a contract bets. Deriv only sells contracts, so a short is the purchase of
#: a falling one, and a contract above fair is shorted by buying its complement.
DIRECTION = {
    "CALL": "long", "CALLE": "long", "HIGHER": "long",
    "PUT": "short", "PUTE": "short", "LOWER": "short",
}  # fmt: skip
#: Spots kept for pairing: a polled quote can arrive after the next tick.
SPOT_HISTORY = 64


class DerivBinaryConfig(StrategyConfig, frozen=True):
    """Prices are per unit of payout, 0..1."""

    #: The Deriv underlying, e.g. `R_75.DERIV`. Every fixed-payout contract the
    #: venue lists on it (`info["underlying"]`) is priced.
    instrument_id: InstrumentId
    #: `fixed` stakes `trade_size`; `kelly` stakes `kelly_fraction` of the Kelly share
    #: of equity, capped at `max_stake`. Either way the stake is the most a contract loses.
    sizing: str = "fixed"
    trade_size: Decimal = Decimal("1")
    #: A quarter of full Kelly: the edge is an estimate, and full Kelly on an
    #: overestimate loses money where a fraction of it only earns less.
    kelly_fraction: float = 0.25
    max_stake: Decimal = Decimal("10")
    #: Deriv refuses a stake below its minimum (0.35 on rise/fall); a smaller one is skipped.
    min_stake: Decimal = Decimal("0.35")
    #: Buy only when quote <= fair - margin. A distance: 0.02 wants two points under fair.
    margin: float = 0.02
    #: Contracts open or being bought at once, from the cache: a refused buy frees its slot.
    max_open: int = 1
    #: A quote whose spot is older than this is a stale feed and is not priced.
    stale_seconds: float = 10.0
    #: Buy and sell back by default: running the rule is the decision to trade it.
    buy_contracts: bool = True
    #: Sell a held contract back when Deriv's bid >= fair + sell_margin.
    sell_margin: float = 0.02
    sell_contracts: bool = True
    #: A real market (gold) has no published volatility: fair value then rests on an
    #: EWMA of its own tick returns, an estimate whose error can exceed Deriv's markup.
    #: So it gets a wider margin, and buys or sells only once `trade_estimated` is set.
    vol_halflife_s: float = 1800.0
    vol_warm_ticks: int = 300
    #: A gap between ticks longer than this (a session close) is not a return.
    vol_max_gap_s: float = 120.0
    estimated_margin: float = 0.05
    trade_estimated: bool = False

    def __post_init__(self) -> None:
        if self.sizing not in SIZINGS:
            raise ValueError(f"sizing={self.sizing!r} is not one of {SIZINGS}")


def kelly_share(fair_value: float, price: float) -> float:
    """Kelly's share of equity for a binary bought at `price` per unit of payout that pays
    with probability `fair_value`: (p - a) / (1 - a), and 0 when there is no edge."""
    if not 0.0 < price < 1.0 or fair_value <= price:
        return 0.0
    return (fair_value - price) / (1.0 - price)


class DerivBinary(Strategy):
    """Prices each contract quote at the tick it was quoted on; buys one below fair by `margin`."""

    def __init__(self, config: DerivBinaryConfig) -> None:
        super().__init__(config)
        self.contracts: dict[InstrumentId, Instrument] = {}
        self.counts: Counter[str] = Counter()
        self.seen: deque[tuple[str, str, float, float, float, float]] = deque(maxlen=100_000)
        self.spots: OrderedDict[int, float] = OrderedDict()
        self.var_per_s = 0.0
        self.var_weight = 0.0
        self.vol_ticks = 0
        self._last_tick: tuple[int, float] | None = None
        self.pending: dict[InstrumentId, QuoteTick] = {}
        self.bids: deque[tuple[str, str, float, float, float, float]] = deque(maxlen=100_000)
        self.selling: dict[ClientOrderId, PositionId] = {}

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
        self.msgbus.subscribe(CONTRACT_TOPIC, self.on_contract)

    @guarded
    def on_trade_tick(self, tick: TradeTick) -> None:
        if tick.instrument_id == self.config.instrument_id:
            self.observe(tick.ts_event, float(tick.price))
            self.spots[tick.ts_event] = float(tick.price)
            while len(self.spots) > SPOT_HISTORY:
                self.spots.popitem(last=False)
            self.price_pending()

    @guarded
    def on_quote_tick(self, tick: QuoteTick) -> None:
        if tick.instrument_id in self.contracts:
            self.pending[tick.instrument_id] = tick
            self.price_pending()

    def observe(self, ts: int, price: float) -> None:
        """Fold a tick into the per-second variance of log returns, EWMA in time."""
        last, self._last_tick = self._last_tick, (ts, price)
        if last is None or price <= 0 or last[1] <= 0:
            return
        dt = (ts - last[0]) / NS
        if not 0 < dt <= self.config.vol_max_gap_s:
            return
        r = math.log(price / last[1])
        keep = math.exp(-dt / self.config.vol_halflife_s)
        self.var_per_s = keep * self.var_per_s + (1 - keep) * (r * r / dt)
        self.var_weight = keep * self.var_weight + (1 - keep)
        self.vol_ticks += 1

    def estimated(self, info: dict) -> bool:
        """True for a real market (forex, metals, crypto), priced on our own volatility
        estimate. Jump and Boom/Crash indices are not: their jumps break the model."""
        return info["underlying"].startswith(("frx", "cry"))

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
        now = self.clock.timestamp_ns()
        if now - quote.ts_event > cfg.stale_seconds * NS:
            self.counts["stale"] += 1
            return
        seconds = float(info["seconds"])
        value = self.value(info, spot, seconds, info.get("barrier"), info.get("barrier2"))
        if value is None:
            return
        ask = float(quote.ask_price)
        gap = ask - value
        guess = self.estimated(info)
        margin = cfg.estimated_margin if guess else cfg.margin
        self.seen.append((info["underlying"], info["contract_type"], seconds, ask, value, gap))
        self.counts["priced_estimated" if guess else "priced"] += 1
        self.log.info(
            f"{contract.id} quote {ask:.4f} fair {value:.4f} gap {gap:+.4f}"
            + (f" (vol estimated {self.sigma():.3f})" if guess else ""),
        )
        if gap >= margin:
            self.overvalued(contract, gap)
        if gap > -margin:
            self.counts["above_fair"] += 1
            return
        self.counts["below_fair"] += 1
        if cfg.buy_contracts and (cfg.trade_estimated or not guess):
            self.buy(contract, value, ask, margin)

    def overvalued(self, contract: Instrument, gap: float) -> None:
        """A quote over fair by the margin is a short. Deriv sells nothing short, so the
        short is its complement, bought when that one quotes under fair."""
        self.counts["overvalued"] += 1
        mine = contract.info.get("complement")
        if not any(c.info.get("deriv_contract") == mine for c in self.contracts.values()):
            self.counts["no_complement"] += 1
            return
        self.log.info(f"{contract.id} {gap:+.4f} over fair: short it by buying {mine}")

    def sigma(self) -> float:
        """Annualised volatility of the underlying from its own ticks."""
        # Divided by the weight gathered so far: an EWMA started at zero reads low until
        # its half-life has passed (0.068 for a true 0.15 after 400 one-second ticks).
        return math.sqrt(self.var_per_s / self.var_weight * YEAR_S) if self.var_weight else 0.0

    def value(self, info: dict, spot: float, seconds: float, barrier, barrier2) -> float | None:
        """Fair value on the underlying's own model, or on its estimated volatility for a
        real market once warm; None, counted, where it has neither."""
        b1, b2 = absolute(spot, barrier), absolute(spot, barrier2)
        try:
            if self.estimated(info):
                if self.vol_ticks < self.config.vol_warm_ticks:
                    self.counts["vol_warming"] += 1
                    return None
                return fair(info["contract_type"], spot, self.sigma(), seconds, b1, b2)
            return value_of(info["underlying"], info["contract_type"], spot, seconds, b1, b2)
        except KeyError:
            self.counts["no_model"] += 1
        except ValueError:
            self.counts["no_closed_form"] += 1
        return None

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

    def stake(self, contract: Instrument, value: float, ask: float) -> Decimal:
        """The stake for this buy: `trade_size`, or the fractional Kelly share of equity."""
        cfg = self.config
        if cfg.sizing == "fixed":
            return cfg.trade_size
        account = self.portfolio.account(contract.id.venue)
        equity = float(account.balance_total(contract.quote_currency)) if account else 0.0
        share = cfg.kelly_fraction * kelly_share(value, ask)
        return min(Decimal(str(round(share * equity, 2))), cfg.max_stake)

    def buy(self, contract: Instrument, value: float, ask: float, margin: float) -> None:
        """A stake in quote quantity; the venue refuses a quote that moved above `max_price`."""
        cfg = self.config
        if self.open_now() >= cfg.max_open:
            self.counts["capped"] += 1
            return
        stake = self.stake(contract, value, ask)
        if stake < cfg.min_stake:
            self.counts["below_min_stake"] += 1
            return
        direction = DIRECTION.get(contract.info["contract_type"], "neutral")
        order = self.order_factory.market(
            contract.id,
            OrderSide.BUY,
            Quantity(stake, 2),
            quote_quantity=True,
            tags=[f"direction:{direction}"],
        )
        self.submit_order(order, params={"max_price": round(value - margin, 4)})
        self.counts["bought"] += 1
        self.counts[f"bought_{direction}"] += 1

    @guarded
    def on_contract(self, update: dict) -> None:
        """A held contract revalued: sell it back when Deriv bids `sell_margin` over fair."""
        cfg = self.config
        contract = self.contracts.get(update["instrument_id"])
        if update["strategy_id"] != self.id or contract is None:
            return
        position = update["position_id"]
        if position in self.selling.values() or self.cache.position(position) is None:
            return
        info = contract.info
        seconds = update["expiry"] - update["spot_time"]
        if seconds <= 0:
            return
        value = self.value(
            info,
            update["spot"],
            float(seconds),
            update.get("barrier") or update.get("high_barrier"),
            update.get("low_barrier"),
        )
        if value is None:
            return
        gap = update["bid"] - value
        self.bids.append(
            (info["underlying"], info["contract_type"], seconds, update["bid"], value, gap)
        )
        self.counts["held_priced"] += 1
        guess = self.estimated(info)
        if gap < (cfg.estimated_margin if guess else cfg.sell_margin):
            return
        self.counts["above_fair_bid"] += 1
        if not cfg.sell_contracts or not update["sellable"] or (guess and not cfg.trade_estimated):
            return
        order = self.order_factory.market(
            contract.id,
            OrderSide.SELL,
            Quantity(update["units"], 2),
            reduce_only=True,
        )
        self.submit_order(order, position_id=position)
        self.selling[order.client_order_id] = position
        self.counts["sold"] += 1

    def on_order_rejected(self, event: OrderRejected) -> None:
        """A refused sale (Deriv refuses one before the entry tick) is offered again."""
        self.selling.pop(event.client_order_id, None)

    def on_order_denied(self, event: OrderDenied) -> None:
        self.selling.pop(event.client_order_id, None)

    def on_stop(self) -> None:
        self.log.info(f"quotes: {dict(self.counts)}")
