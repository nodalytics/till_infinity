"""The zones rule as one Nautilus strategy, to see what the scaffolding was for.

`till_infinity`'s version is `class ZonesEdge(Zones, ManagedExit, EdgeEntry)` -
four-way inheritance over a 1,557-line `Desk`, with two sibling classes that
differ only in how they enter, and a `ManagedExit` that moves the stop itself
off every quote tick across 1,533 lines of `exits.py`.

This is the same rule in the shape of
`research/refs/nautilus_market_making/strategy.py`: a frozen config, one
`Strategy`, read top to bottom.

**The signal is imported, not rewritten.** `BjorgumLevels` nominates the zones
and `side_of` scores the crossing, both from the production package, because
the question here is what the *scaffolding* was for - not whether the alpha
survives being retyped.

**The exit is the whole point.** `order_factory.bracket()` takes
`sl_trigger_price`, `sl_trailing_offset` and `tp_price` and the venue holds all
three. That is the replacement for moving a stop by hand: the broker trails it
whether or not this process is running, whether or not a tick arrived, and
whether or not a `modify_order` was accepted - and that gap is where
`statespace-surprise` lost $2,552.

Not a port. The production rule also does sizing, session awareness,
journalling and refusal accounting, none of which is here, and the point of
writing it this way is to find out which of those actually needs a base class.
"""

from __future__ import annotations

from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, OrderType, TimeInForce, TrailingOffsetType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.facts.crossing import side_of
from till_infinity.indicators.levels import BjorgumLevels

from ._entry import CANDLE_TOLERANCE_VOL, Arrival, confirmed, rejected_at, resting_price
from ._sizing import quantity_for


class ZonesConfig(StrategyConfig, frozen=True):
    """Every parameter, as a typed field. The production equivalent is a
    1,814-line `config.py` plus a `Tuning` class that reads the environment."""

    instrument_id: InstrumentId
    bar_type: BarType
    trade_size: Decimal
    mode: str = "touch"
    #: Stop distance and trail, both in ATR of the zone that fired.
    stop_atr: Decimal = Decimal("1.0")
    trail_atr: Decimal = Decimal("1.0")
    target_atr: Decimal = Decimal("2.0")
    left: int = 10
    right: int = 10
    atr_len: int = 14

    #: This rule's share of the account, from `node/promotion.Allocation.of`:
    #: 0.05 at the small rung, 1.0 at full, 0.0 for a rung that may not trade.
    #: **Sizing reads this and not the balance.** Seventeen rules each sizing
    #: against the full account authorise seventeen times the risk any one of
    #: them thinks it is taking.
    allocation: float = 1.0

    #: Fraction of this rule's allocation to risk per trade. **0 means use the
    #: flat `trade_size`**, which is what every port shipped with, so this
    #: changes nothing until a number is set.
    risk: float = 0.0
    #: Which entry mechanism. `edge` places at market now, `resting` leaves a
    #: limit at the zone edge, `arrival` waits for price to come back to it and
    #: for a witness to confirm. `leaves.py` ran these as three classes;
    #: `strategies/_entry.py` says why one rule with a style is enough here.
    entry: str = "edge"
    #: Resting only. Give up the venue-side order rather than send one that
    #: will be refused, when the price cannot be pushed clear of its own stop.
    give_up_when_crowded: bool = True
    #: Arrival only. Volatility units of turn required to confirm. Zero asks
    #: for no turn, and with `require_candle` false that makes arrival a pure
    #: trigger.
    require_turn_vol: float = 0.0
    #: Arrival only. Require a bar that reached the level and closed away.
    require_candle: bool = True
    #: Arrival only. Insist on both witnesses rather than either.
    needs_both_witnesses: bool = False


class Zones(Strategy):
    """Enter when price crosses a Bjorgum zone; let the venue hold the exit."""

    def __init__(self, config: ZonesConfig) -> None:
        super().__init__(config)
        self.levels = BjorgumLevels(left=config.left, right=config.right, atr_len=config.atr_len)
        self.instrument = None
        self._inside: dict[float, bool] = {}
        #: The level `arrival` is waiting for, unused by the other two styles.
        self._waiting = Arrival()

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        # Nautilus feeds the indicator; nothing here calls `update` by hand.
        self.register_indicator_for_bars(self.config.bar_type, self.levels)
        self.subscribe_bars(self.config.bar_type)

    def on_bar(self, bar: Bar) -> None:
        if (
            not self.levels.initialized
            or self.portfolio.is_net_long(self.config.instrument_id)
            or self.portfolio.is_net_short(self.config.instrument_id)
        ):
            return  # one position at a time; the cache is the state

        close = float(bar.close)
        if self._waiting.armed:
            # A wait is served before a fresh scan, so one armed level cannot
            # be replaced by another on every bar and never fire.
            self._on_arrival(bar, close)
            return

        for zone in self.levels.zones:
            was = self._inside.get(zone.at, False)
            now = float(zone.bottom) <= close <= float(zone.top)
            self._inside[zone.at] = now
            side = side_of(zone, self.config.mode, was=was, now=now, close=close, seen=False)
            if side:
                self._enter(side, float(zone.atr), bar)
                return

    def _enter(self, side: int, atr: float, bar: Bar) -> None:
        """Place by the configured mechanism. See `strategies/_entry.py`.

        `edge` is the default and the only one that needs nothing from the
        venue, which is why `TRADING_ENTRIES` defaults to it. An unknown name
        raises rather than falling back to market: a typo that quietly places
        a different kind of order than the operator asked for is worse than a
        desk that refuses to start.
        """
        style = self.config.entry
        if style == "edge":
            self._at_market(side, atr, bar)
        elif style == "resting":
            self._rest(side, atr, bar)
        elif style == "arrival":
            self._park(side, atr, bar)
        else:
            raise ValueError(f"entry={style!r} is not a mechanism. Known: edge, resting, arrival.")

    def _park(self, side: int, atr: float, bar: Bar) -> None:
        """Wait for price to come back to this zone's edge.

        **Re-asked, not resurrected.** Nothing of the decision is stored: the
        trigger and the side are, and `on_bar` runs the whole rule again on the
        bar price arrives. The old `ArrivalEntry` had to park a payload and
        replay it because `Desk.decide` was driven by proposals; a rule that
        re-decides every bar gets that property for free.
        """
        self._waiting.arm(
            trigger=float(bar.close),
            side=side,
            now=self.clock.timestamp(),
            vol=atr,
        )
        self.log.info(f"parked {side:+d} at {float(bar.close):.5f}, waiting for arrival")

    def _on_arrival(self, bar: Bar, close: float) -> None:
        """Serve a parked wait: expiry, arrival, then the witnesses."""
        wait = self._waiting
        side, trigger, vol = wait.side, wait.trigger, wait.vol
        if not wait.reached(close, now=self.clock.timestamp()):
            if wait.dropped:
                self.log.info(f"dropped the wait: {wait.dropped}")
                wait.dropped = ""
            return
        held = confirmed(
            turn=side * (close - trigger) / vol if vol > 0 else 0.0,
            wants_turn=float(self.config.require_turn_vol),
            candle=rejected_at(
                trigger,
                side=side,
                high=float(bar.high),
                low=float(bar.low),
                close=close,
                tolerance=CANDLE_TOLERANCE_VOL * vol,
            ),
            wants_candle=bool(self.config.require_candle),
            needs_both=bool(self.config.needs_both_witnesses),
        )
        if held:
            self.log.info(f"arrived unconfirmed at {trigger:.5f}: {held}")
            return
        wait.forget("confirmed")
        wait.dropped = ""
        self._at_market(side, vol, bar)

    def _rest(self, side: int, atr: float, bar: Bar) -> None:
        """Leave the bracket with the venue as a limit at the zone edge.

        The price is pushed clear of the venue's minimum where it has to be,
        and the order is given up rather than refused where that push would
        walk the entry through its own stop - see `_entry.resting_price`.
        """
        price = float(bar.close)
        stop = price - side * float(self.config.stop_atr) * atr
        tick = self.cache.quote_tick(self.config.instrument_id)
        at = resting_price(
            self.instrument,
            side=side,
            entry=price,
            stop=stop,
            reference=(float(tick.bid_price) + float(tick.ask_price)) / 2.0 if tick else None,
            give_up_when_crowded=bool(self.config.give_up_when_crowded),
        )
        if at is None:
            self.log.info(f"not resting {side:+d}: no room between the venue minimum and the stop")
            return
        self._at_market(side, atr, bar, limit=at)

    def _at_market(self, side: int, atr: float, bar: Bar, limit: float | None = None) -> None:
        """One bracket: entry, stop that trails itself, and a target.

        The three legs are contingent by construction - Nautilus cancels the
        survivor when one fills, which is what `manage_contingent_orders` is
        for and what the production desk does by hand.
        """
        # The stop and target are measured from where the order will fill, so
        # a rest that was pushed clear of the venue minimum keeps its geometry
        # rather than carrying the unpushed bar close's.
        price = limit if limit is not None else float(bar.close)
        stop = price - side * float(self.config.stop_atr) * atr
        target = price + side * float(self.config.target_atr) * atr
        qty = quantity_for(self, abs(price - stop))
        if qty is None:
            return
        bracket = self.order_factory.bracket(
            instrument_id=self.config.instrument_id,
            order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
            quantity=qty,
            # **The whole bracket rests, not just the entry.** Nautilus holds
            # the stop and target against a limit entry the same way, so the
            # window where a position exists with no stop never opens - which
            # is what `entries.py` had to handle by hand with `_protect`.
            entry_order_type=OrderType.LIMIT if limit is not None else OrderType.MARKET,
            entry_price=self.instrument.make_price(limit) if limit is not None else None,
            sl_trigger_price=self.instrument.make_price(stop),
            # **The stop trails at the venue.** This one argument is the
            # replacement for exits.py.
            sl_trailing_offset=Decimal(str(float(self.config.trail_atr) * atr)),
            sl_trailing_offset_type=TrailingOffsetType.PRICE,
            tp_price=self.instrument.make_price(target),
            time_in_force=TimeInForce.GTC,
        )
        self.submit_order_list(bracket)
        self.log.info(f"zone {side:+d} at {price}, stop {stop:.5f} trailing {atr:.5f}")

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)
