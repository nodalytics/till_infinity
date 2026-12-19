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

**The exit is half the point, and the half this file used to get wrong.**
`order_factory.bracket()` takes `sl_trigger_price` and `tp_price`, and the
venue does hold those: on MT5 they become `sl` and `tp` on the entry request,
so the broker enforces them whether or not this process is running. That part
is real and it is why the bracket stays.

**What was not real was the trail.** This call also passed
`sl_trailing_offset`, and `bracket()` ignores it unless `sl_order_type` is
`TRAILING_STOP_MARKET` - which `venues/mt5/execution.py` refuses by name,
rejecting the whole bracket. So the offset was dropped, the stop was fixed,
and the comment here claimed the broker was trailing it. The trail now runs
from `on_bar` through `_exit.advance`, so **this process must be alive for the
stop to tighten**. A dead process leaves the stop where the venue holds it.

**This one brackets its own entry** rather than calling
`_exit.submit_protected`, because a bracket order is the venue's own
all-or-nothing and a zone rule's stop is known at the moment it decides.
`tests/test_desks.py` records that the other seven do not, which is why there
is no base class asserting one exit shape.
"""

from __future__ import annotations

from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, OrderType, TimeInForce
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.facts.crossing import side_of
from till_infinity.indicators.levels import BjorgumLevels

from ..risk.overlap import cooling, holder
from ._booking import refused
from ._entry import CANDLE_TOLERANCE_VOL, Arrival, confirmed, rejected_at, resting_price
from ._exit import Trailing, advance, improve, stand_down
from ._record import closed, decision, guarded, refusal
from ._sizing import quantity_for
from ._warm import warm


class ZonesConfig(StrategyConfig, frozen=True):
    """Every parameter, as a typed field. The production equivalent is a
    1,814-line `config.py` plus a `Tuning` class that reads the environment."""

    instrument_id: InstrumentId
    bar_type: BarType
    trade_size: Decimal
    #: One of `facts/crossing.MODES`. **`reject`, because that is what was
    #: measured.** This field read `"touch"` until then,
    #: which is not a mode at all: `side_of` raised `ValueError` on the first
    #: zone that fired, so the rule could not run at its own default and only
    #: an explicitly-passed `mode` ever worked.
    mode: str = "reject"
    #: Stop distance and trail, both in ATR of the zone that fired.
    stop_atr: Decimal = Decimal("1.0")
    trail_atr: Decimal = Decimal("1.0")
    target_atr: Decimal = Decimal("2.0")
    left: int = 10
    right: int = 10
    atr_len: int = 14
    #: Bars of history the levels are built from at start, rather than from live bars
    #: alone after every restart.
    warm_bars: int = 500

    #: This rule's share of the account, from `node/promotion.Allocation.of`:
    #: 0.05 at the small rung, 1.0 at full, 0.0 for a rung that may not trade.
    #: **Sizing reads this and not the balance.** Seventeen rules each sizing
    #: against the full account authorise seventeen times the risk any one of
    #: them thinks it is taking.
    allocation: float = 1.0

    #: Fraction of this rule's allocation to risk per trade, against the stop. 0 means
    #: the flat `trade_size`, which the node sets to one unit of anything: $1 of
    #: EURUSD, $44,000 of R_75. So the default is the same 0.5% as `bands`.
    risk: float = 0.005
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
        #: The stop the venue holds, and where this process last put it.
        self._trailing = Trailing()

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        # Nautilus feeds the indicator; nothing here calls `update` by hand.
        self.register_indicator_for_bars(self.config.bar_type, self.levels)
        self.subscribe_bars(self.config.bar_type)
        warm(self, self.config.bar_type, self.config.warm_bars, self._warmed)

    def _warmed(self, request: object) -> None:
        state = "ready" if self.levels.initialized else "still cold"
        self.log.info(f"{request} warmed; levels {state}")

    @guarded
    def on_bar(self, bar: Bar) -> None:
        # Tightened before the bar is used for anything else.
        advance(self, self._trailing, float(bar.close))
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
            refusal(self, rule="zones", why="no_room_to_rest", side=side)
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
            refusal(self, rule="zones", why="unsized", side=side, atr=atr)
            return
        tags = decision(
            self,
            rule="zones",
            side=side,
            stop_distance=abs(price - stop),
            stop_vol=float(self.config.stop_atr),
            mode=self.config.mode,
        )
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
            tp_price=self.instrument.make_price(target),
            time_in_force=TimeInForce.GTC,
            entry_tags=tags,
        )
        now = self.clock.timestamp_ns()
        if wait := cooling(self.cache, self.config.instrument_id, side, now, self.id):
            self.log.info(f"declined {side:+d}: {wait}")
            return
        taken = holder(self.cache, self.config.instrument_id, side)
        if taken is not None:
            self.log.info(f"declined {side:+d}: {taken} holds the same bet")
            improve(self, self.config.instrument_id, side, stop=stop, target=target)
            return
        if refused(self, self.config.instrument_id, side):
            return
        self.submit_order_list(bracket)
        # **The trail is this process's job.** `sl_trailing_offset` used to sit
        # in the call above and did nothing: `bracket()` ignores it without
        # `sl_order_type=TRAILING_STOP_MARKET`, and that leg shape
        # `venues/mt5/execution.py` refuses by name. The bracket's stop is
        # the floor the venue holds; `advance` tightens it from `on_bar`.
        protect = next((o for o in bracket.orders if o.order_type == OrderType.STOP_MARKET), None)
        if protect is not None:
            self._trailing.hold(
                order_id=protect.client_order_id,
                at=stop,
                offset=float(self.config.trail_atr) * atr,
                side=side,
            )
        self.log.info(f"zone {side:+d} at {price}, stop {stop:.5f} trailing {atr:.5f}")

    def on_position_closed(self, event) -> None:
        position = self.cache.position(event.position_id)
        if position is not None:
            closed(self, position, rule="zones")

    def on_stop(self) -> None:
        # A deploy is a stop: positions and their stops stay with the venue, and the
        # restarted node re-attaches to them. Only waiting entries are cancelled.
        stand_down(self, self.config.instrument_id)
