"""H4 impulse plus imbalance, entered at market or at the signal's midpoint.

`docs/impulse-pullback.md` has both arms. The midpoint beats a market entry by
+0.135 R on EURUSD and loses to it by 0.003 R on gold, and a distance-matched
placebo took the level on both: registered and unpromoted, claiming no edge.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import NamedTuple

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators.averages import MovingAverageType
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, OrderType, TimeInForce
from nautilus_trader.model.events import OrderDenied, OrderRejected, PositionOpened
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId, PositionId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.facts import costs
from till_infinity.facts.timeframes import seconds_of

from ..risk import exposure
from ._booking import refused
from ._record import decision, guarded, refusal
from ._sizing import quantity_for

#: Entry at the next fine bar's close, the arm that carries the return.
MARKET = "market"
#: A limit at `(high + low) / 2` of the signal candle, the rule as published.
MIDPOINT = "midpoint"
ENTRIES = (MARKET, MIDPOINT)

#: The signal clock, in seconds. Epoch-aligned, so 00:00/04:00/.../20:00 UTC.
SIGNAL_SECONDS = 14_400

#: How much finer than the signal clock the fed bar must be. An H4 bar cannot
#: order a limit touch against its own extreme: the two defensible candle
#: conventions differ by 0.17 R a trade against a 0.14 R claim, and a
#: driftless walk paid +0.103 R under the optimistic one. So the fine clock is
#: the measurement, and a rule fed its own signal bar is measuring its fills.
FILL_RATIO = 16

#: Which branch each bar took. A quiet rule and a dead rule read alike without
#: these - `rsi` emitted 179 longs and 0 shorts with nothing raised.
COUNTS = (
    "signals",
    "grouped",
    "entered",
    "expired",
    "timed_out",
    "dear",
    "unsized",
    "unquoted",
    "refused",
    "naked",
    "stranded",
)


class Candle(NamedTuple):
    """One closed signal candle, with the bucket index it was filed under."""

    bucket: int
    open: float
    high: float
    low: float
    close: float


@dataclass
class Buckets:
    """Epoch-aligned OHLC candles rolled up from a finer clock.

    `push` returns the candle that just closed, or `None`. A bar is filed by
    its own stamp, which this reads as the bar's **open**: the deep store's
    last Friday stamp is 21:55 and its first Sunday stamp 21:05.
    """

    seconds: int = SIGNAL_SECONDS
    _key: int | None = field(default=None, repr=False)
    _ohlc: list[float] = field(default_factory=list, repr=False)

    def push(self, bar: Bar) -> Candle | None:
        key = int(bar.ts_event) // (self.seconds * 1_000_000_000)
        high, low, close = float(bar.high), float(bar.low), float(bar.close)
        if self._key == key:
            self._ohlc[1] = max(self._ohlc[1], high)
            self._ohlc[2] = min(self._ohlc[2], low)
            self._ohlc[3] = close
            return None
        done = Candle(self._key, *self._ohlc) if self._key is not None else None
        self._key = key
        self._ohlc = [float(bar.open), high, low, close]
        return done


def impulse_side(
    candles: Sequence[Candle], unit: float, *, range_mult: float, close_pos: float
) -> int:
    """Which way the newest candle reads: +1, -1, or 0 for neither.

    `unit` is the ATR through the **previous** candle, so the signal candle's
    own range never sizes its own stop. The two sides are mutually exclusive,
    so this test *is* the direction, and the imbalance needs three candles.
    """
    if len(candles) < 3 or unit <= 0.0:
        return 0
    now, before = candles[-1], candles[-3]
    span = now.high - now.low
    if span <= 0.0 or span < range_mult * unit:
        return 0
    up = (now.close - now.low) / span
    if up > close_pos and now.low > before.high:
        return 1
    if (1.0 - up) > close_pos and now.high < before.low:
        return -1
    return 0


class ImpulsePullbackConfig(StrategyConfig, frozen=True):
    """Every lever as a typed field, including the two measurement arms."""

    instrument_id: InstrumentId
    #: The **fill** clock, not the signal clock. `_clock_declines` refuses a
    #: bar coarser than `signal_seconds // FILL_RATIO`, which is 15 minutes
    #: for H4; the signal candles are rolled up from this one.
    bar_type: BarType
    trade_size: Decimal
    signal_seconds: int = SIGNAL_SECONDS
    atr_len: int = 14
    range_mult: float = 1.0
    close_pos: float = 2.0 / 3.0
    #: Stop and target distance from the fill, in ATR of the previous candle.
    #: 1.0 on EURUSD and 2.0 on gold, from the specification; `reward` at 1.0
    #: makes the geometry 1:1 and the gross break-even win rate 50%.
    stop_mult: float = 1.0
    reward: float = 1.0
    #: `MARKET` is arm A and `MIDPOINT` arm B. A field and not a copy in a
    #: harness, so the arm and the rule are one detector.
    entry: str = MARKET
    #: Signal candles the limit stays live, and candles a fill is held. Both
    #: 30, which is 120 hours. Counted in candles rather than seconds: a
    #: seconds deadline inside a weekend expires on the gap.
    valid_candles: int = 30
    hold_candles: int = 30
    #: True takes one position at a time; the measured headline arm overlaps.
    serial: bool = False
    #: Trade the opposite side at the same fill and distances. The accounting
    #: check: real plus mirror must read zero, up to the tie rule.
    mirror: bool = False
    #: Refuse while a correlated instrument is already open. **Off by default,
    #: because it changes what the book holds, not just what it reports.** Gold
    #: and silver are one bet: 623 of 623 overlapping trades took the same side.
    #: See `risk.exposure.GROUPS`.
    one_per_group: bool = False
    risk: float = 0.005
    cost_share: float = costs.MAX_SPREAD_RISK_FRACTION
    #: This rule's share of the account, from `node/promotion.Allocation.of`.
    #: Sizing reads this and not the balance.
    allocation: float = 1.0


class ImpulsePullback(Strategy):
    """An H4 impulse that leaves an imbalance, taken with the move."""

    def __init__(self, config: ImpulsePullbackConfig) -> None:
        super().__init__(config)
        self.instrument = None
        self.atr = AverageTrueRange(config.atr_len, ma_type=MovingAverageType.WILDER)
        self.buckets = Buckets(config.signal_seconds)
        self.candles: deque[Candle] = deque(maxlen=3)
        #: Signal candles closed, which is the clock both deadlines count on.
        self.closed = 0
        self.placed_on: dict[ClientOrderId, int] = {}
        self.opened_on: dict[PositionId, int] = {}
        self.flattened: set[PositionId] = set()
        self.counts = dict.fromkeys(COUNTS, 0)

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        if why := self._clock_declines():
            # Refused out loud: a rule that can never fire and a quiet market
            # read identically in a log, and 106 of 192 desks once said so.
            self.log.error(why)
            self.stop()
            return
        if self.config.entry not in ENTRIES:
            self.log.error(f"entry={self.config.entry!r} is not one of {ENTRIES}")
            self.stop()
            return
        self.subscribe_bars(self.config.bar_type)
        # Subscribed for the cache, not for a handler: the cost gate divides
        # the round trip by the stop. No order moves off a tick here.
        self.subscribe_quote_ticks(self.config.instrument_id)

    def _clock_declines(self) -> str:
        """Why this rule will not run on the configured clock, or empty.

        Refused rather than run coarse: a rule deciding on the signal bar it
        measures submits at that candle's close, which is the fill leak worth
        0.17 R a trade. See `FILL_RATIO`.
        """
        step = seconds_of(self.config.bar_type)
        bucket = self.config.signal_seconds
        if step <= 0.0:
            return f"{self.config.bar_type} is not a time bar, so it builds no {bucket}s candle"
        ceiling = bucket // FILL_RATIO
        if step > ceiling or bucket % int(step):
            return (
                f"{self.config.bar_type} is {step:.0f}s: a {bucket}s signal needs a fill clock "
                f"that divides it and is no coarser than {ceiling}s"
            )
        return ""

    @guarded
    def on_bar(self, bar: Bar) -> None:
        """Roll the fine bar into its signal candle; decide only when one closes."""
        done = self.buckets.push(bar)
        if done is None:
            return
        # Read before the fold, which is what makes the unit `ATR[i-1]`.
        unit = float(self.atr.value) if self.atr.initialized else 0.0
        self.atr.update_raw(done.high, done.low, done.close)
        self.candles.append(done)
        self.closed += 1
        self._expire()
        self._clock()
        side = impulse_side(
            self.candles,
            unit,
            range_mult=self.config.range_mult,
            close_pos=self.config.close_pos,
        )
        if side == 0:
            return
        self.counts["signals"] += 1
        if self.config.serial and self.cache.positions_open(
            instrument_id=self.config.instrument_id
        ):
            return
        self._enter(side, done, unit, float(bar.close))

    def _enter(self, side: int, signal: Candle, unit: float, market: float) -> None:
        """One bracket: the entry, and the stop and target the venue holds.

        `market` is the close of the first fine bar of candle `i+1`, which is
        where a bar-fed engine fills - one fine bar after the open the
        specification names, and never the signal candle's own close.
        """
        traded = -side if self.config.mirror else side
        risk = self.config.stop_mult * unit
        if risk <= 0.0:
            return
        level = self._level(signal) if self.config.entry == MIDPOINT else None
        reference = market if level is None else level
        if level is not None and (level - market) * traded >= 0.0:
            # A limit already through the market is a market order wearing a
            # limit's name, and it would fill on the signal candle's own bar.
            self.log.info(f"pullback {traded:+d} declined: {level:.5f} is not behind {market:.5f}")
            return
        if why := self._too_dear(risk):
            self.log.info(f"pullback {traded:+d} declined: {why}")
            return
        open_feeds = (
            [p.instrument_id.symbol.value for p in self.cache.positions_open()]
            if self.config.one_per_group
            else []
        )
        if held := self._group_held(open_feeds):
            self.counts["grouped"] += 1
            self.log.info(f"pullback {traded:+d} declined: {held} is open and is the same bet")
            refusal(self, rule="impulse_pullback", why="grouped", side=traded, stop=risk)
            return
        qty = quantity_for(self, risk)
        if qty is None:
            self.counts["unsized"] += 1
            refusal(self, rule="impulse_pullback", why="unsized", side=traded, stop=risk)
            return
        if refused(self, self.config.instrument_id, traded):
            return
        self._bracket(traded, qty, reference, risk, level)

    def _group_held(self, open_feeds: Sequence[str]) -> str:
        """A correlated instrument already held, or "".

        Takes the feeds rather than reading `self.cache`, which Nautilus makes
        read-only: a helper that reaches for it cannot be tested without
        patching an attribute that will not take a patch.
        """
        return exposure.group_held(self.config.instrument_id.symbol.value, open_feeds)

    def _level(self, signal: Candle) -> float:
        """The limit price: the midpoint, reflected about the close when mirrored.

        Reflected and not reused, because a sell limit at a level below the
        market cannot rest. So the mirror of arm B holds the distance and
        flips the side, which is weaker than arm A's fill-identical mirror.
        """
        mid = 0.5 * (signal.high + signal.low)
        return 2.0 * signal.close - mid if self.config.mirror else mid

    def _too_dear(self, risk: float) -> str:
        """Why the round trip is unaffordable against the stop, or empty.

        A missing quote is counted and allowed through rather than refused: a
        bars-only catalogue would otherwise decline every signal and report a
        quiet market, which is this desk's most repeated measurement failure.
        """
        quote = self.cache.quote_tick(self.config.instrument_id)
        if quote is None:
            self.counts["unquoted"] += 1
            return ""
        spread = float(quote.ask_price) - float(quote.bid_price)
        if dear := costs.too_expensive(spread, risk, self.config.cost_share):
            self.counts["dear"] += 1
            return dear
        return ""

    def _bracket(
        self, traded: int, qty, reference: float, risk: float, level: float | None
    ) -> None:
        """Submit the entry and its two barriers as the venue's own bracket.

        `bracket()` and not `_exit.submit_protected`, because Nautilus holds
        the stop and target against a *limit* entry the same way: the window
        where a position exists with no stop never opens.
        """
        stop = reference - traded * risk
        target = reference + traded * self.config.reward * risk
        tags = decision(
            self,
            rule="impulse_pullback",
            side=traded,
            stop_distance=risk,
            reason="impulse-imbalance",
            level=level,
            mirror="1" if self.config.mirror else None,
        )
        bracket = self.order_factory.bracket(
            instrument_id=self.config.instrument_id,
            order_side=OrderSide.BUY if traded > 0 else OrderSide.SELL,
            quantity=qty,
            entry_order_type=OrderType.LIMIT if level is not None else OrderType.MARKET,
            entry_price=self.instrument.make_price(level) if level is not None else None,
            sl_trigger_price=self.instrument.make_price(stop),
            tp_price=self.instrument.make_price(target),
            time_in_force=TimeInForce.GTC,
            entry_tags=tags,
        )
        self.submit_order_list(bracket)
        self.placed_on[bracket.first.client_order_id] = self.closed
        self.counts["entered"] += 1
        self.log.info(
            f"pullback {traded:+d} at {'market' if level is None else f'{level:.5f}'}, "
            f"stop {stop:.5f}, target {target:.5f}, qty {qty}"
        )

    def _expire(self) -> None:
        """Cancel an entry that has waited out its validity, in candles."""
        for order_id, placed in list(self.placed_on.items()):
            if self.closed - placed < self.config.valid_candles:
                continue
            self.placed_on.pop(order_id, None)
            order = self.cache.order(order_id)
            if order is None or not order.is_open:
                continue
            self.cancel_order(order)
            self.counts["expired"] += 1

    def _clock(self) -> None:
        """Close a position that has run out of candles, and its barriers with it.

        The barriers are cancelled **before** the close, because a reduce-only
        leg left working against a flat book is refused by the venue - 217 of
        302 in an earlier study, leaving most trades a target and no stop.
        """
        for position_id, opened in list(self.opened_on.items()):
            if self.closed - opened < self.config.hold_candles:
                continue
            self.opened_on.pop(position_id, None)
            position = self.cache.position(position_id)
            if position is None or position.is_closed:
                continue
            self._flatten(position)
            self.counts["timed_out"] += 1

    @guarded
    def on_order_rejected(self, event: OrderRejected) -> None:
        """The venue refused a leg."""
        self._naked(event.client_order_id, event.reason)

    @guarded
    def on_order_denied(self, event: OrderDenied) -> None:
        """This node's own risk engine refused a leg."""
        self._naked(event.client_order_id, event.reason)

    def _naked(self, order_id: ClientOrderId, reason: str) -> None:
        """Flatten a position whose barrier was refused, rather than run it bare.

        A stop already through the market when the entry fills is rejected,
        and the contingency rejects its target with it, so the position would
        otherwise run to the time exit with nothing holding it.
        """
        self.counts["refused"] += 1
        refusal(self, rule="impulse_pullback", why=f"leg refused: {reason}")
        order = self.cache.order(order_id)
        if order is None or order.position_id is None:
            return
        position = self.cache.position(order.position_id)
        if position is None or position.is_closed:
            return
        if position.id in self.flattened:
            return
        self.opened_on.pop(position.id, None)
        if not self._flatten(position):
            return
        self.counts["naked"] += 1
        self.log.error(f"pullback barrier refused, flattened {position.id}: {reason}")

    def _flatten(self, position) -> bool:
        """Cancel the position's working orders, then close it.

        In that order: a reduce-only leg left working against a flat book is
        refused by the venue - 217 of 302 in an earlier study, leaving most
        trades a target and no stop.
        """
        self.flattened.add(position.id)
        for order in self.cache.orders_open(instrument_id=self.config.instrument_id):
            if order.position_id == position.id:
                self.cancel_order(order)
        floor = self.instrument.min_quantity
        if floor is not None and position.quantity < floor:
            # A partial fill below the venue's minimum cannot be closed at
            # all: the reduce-only order is denied for its size. Nothing to
            # submit, so say so rather than leave a denial in the log.
            self.counts["stranded"] += 1
            self.log.error(f"pullback {position.id} is {position.quantity}, below {floor}")
            return False
        self.close_position(position)
        return True

    def on_position_opened(self, event: PositionOpened) -> None:
        """Stamp the candle a position opened on, for `_clock`."""
        self.opened_on[event.position_id] = self.closed
        self.placed_on.pop(event.opening_order_id, None)

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)
