"""The bands rule: a moving-average turn, its stop, its size and its orders.

Entry, exits, reason and order management in one file, which is the whole
claim. Production reaches the same decision through `BandsEdge` over `Desk`,
a payload dict and a `decide()` that parses it back.

Sizing lives here as a method rather than in a base class: it is four lines of
arithmetic over `portfolio.equity`, and putting it behind `Desk._sized` is what
made it 62 lines and unavailable to anything that is not a Desk.
"""

from __future__ import annotations

import math

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators.averages import MovingAverageFactory, MovingAverageType
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, TimeInForce
from nautilus_trader.model.events import PositionChanged, PositionOpened
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from ..indicators.knn import NearestNeighbours, agreement
from ..risk.overlap import signalled
from ..utils.dust import live
from ._entry import CANDLE_TOLERANCE_VOL, Arrival, confirmed, rejected_at, resting_price
from ._exit import Trailing, abandon, advance, stand_down, submit_protected
from ._record import decision, guarded, refusal
from ._sizing import quantity_for
from ._spot import close, fit_exits
from ._warm import warm


class BandsConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    bar_type: BarType
    fast_span: int = 20
    slow_span: int = 50
    atr_span: int = 14
    #: "cross" takes the side from fast against slow; "break" from the close
    #: against slow.
    mode: str = "cross"
    #: Volatility units from the entry to the stop.
    stop_vol: float = 3.0
    #: Share of equity risked per trade, against the stop distance.
    risk: float = 0.005
    #: Exit when the pair turns the other way, not only on the stop.
    exit_on_turn: bool = True

    #: This rule's share of the account, from `node/promotion.Allocation.of`:
    #: 0.05 at the small rung, 1.0 at full, 0.0 for a rung that may not trade.
    #: **Sizing reads this and not the balance.** Seventeen rules each sizing
    #: against the full account authorise seventeen times the risk any one of
    #: them thinks it is taking.
    allocation: float = 1.0
    #: Which entry mechanism. `edge` places at market now, `resting` leaves a
    #: limit at the signal price, `arrival` waits for price to come back to it
    #: and for a witness to confirm. `leaves.py` ran these as three classes
    #: per rule; `strategies/_entry.py` says why one rule with a style is
    #: enough here.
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
    #: Bars of history to warm the averages and the ATR from at start. Without them the
    #: 50-bar average waits 50 live bars after every restart: 12.5 hours at 15m.
    warm_bars: int = 200
    #: Record whether the nearest-neighbours vote agrees with each entry. Never gates.
    knn: bool = True
    knn_k: int = 5
    knn_lags: int = 3
    knn_window: int = 1000


class Bands(Strategy):
    def __init__(self, config: BandsConfig) -> None:
        super().__init__(config)
        self.fast = MovingAverageFactory.create(config.fast_span, MovingAverageType.EXPONENTIAL)
        self.slow = MovingAverageFactory.create(config.slow_span, MovingAverageType.EXPONENTIAL)
        self.atr = AverageTrueRange(config.atr_span)
        self.knn = (
            NearestNeighbours(k=config.knn_k, window=config.knn_window, lags=config.knn_lags)
            if config.knn
            else None
        )
        self.instrument = None
        self.standing = 0
        #: The level `arrival` waits for; unused by the other two styles.
        self._waiting = Arrival()
        #: The stop the venue holds, and where this process last put it.
        self._trailing = Trailing()

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        for indicator in (self.fast, self.slow, self.atr, self.knn):
            if indicator is not None:
                self.register_indicator_for_bars(self.config.bar_type, indicator)
        self.subscribe_bars(self.config.bar_type)
        warm(self, self.config.bar_type, self.config.warm_bars, self._warmed)

    def _warmed(self, request: object) -> None:
        ready = self.fast.initialized and self.slow.initialized and self.atr.initialized
        self.log.info(f"{request} warmed; bands {'ready' if ready else 'still cold'}")

    @guarded
    def on_bar(self, bar: Bar) -> None:
        if not (self.fast.initialized and self.slow.initialized and self.atr.initialized):
            return
        # **The stop is tightened before the bar is used for anything else.**
        # A signal that closes the position would otherwise cancel the stop
        # this bar had already earned.
        advance(self, self._trailing, float(bar.close))
        # A parked wait is served before a fresh scan, so one bar does not both
        # fire an arrival and open a second signal behind it.
        if self._serve_arrival(bar, self._enter):
            return
        side = self.side(
            self.config.mode, float(bar.close), float(self.fast.value), float(self.slow.value)
        )
        signalled(self.cache, self.config.instrument_id, side, self.id, self.clock.timestamp_ns())
        if self.standing == 0:
            # After a restart the standing is gone but a position may not be: it is the
            # side to turn against, or its exit on the turn is missed.
            for held in self.cache.positions_open(
                instrument_id=self.config.instrument_id, strategy_id=self.id
            ):
                self.standing = 1 if held.is_long else -1
        if side in (0, self.standing):
            return
        turned_against = self.standing != 0 and side == -self.standing
        self.standing = side
        if turned_against and self.config.exit_on_turn:
            for position in self.cache.positions_open(
                instrument_id=self.config.instrument_id, strategy_id=self.id
            ):
                close(self, position)
        if live(self.cache, self.cache.positions_open(instrument_id=self.config.instrument_id)):
            return
        self._dispatch(side, float(bar.close), float(self.atr.value), self._enter)

    @staticmethod
    def side(mode: str, close: float, fast: float, slow: float) -> int:
        """Which way the pair reads: +1, -1, or 0 for neither.

        Pure, so `tests/test_simple_bands.py` can check the two modes against
        each other without a venue: `break` reads the close against the slow
        band and `cross` reads the bands against each other, and they disagree
        on exactly the bars where price is between them.
        """
        if mode == "break":
            if slow <= 0.0:
                return 0
            return 1 if close > slow else (-1 if close < slow else 0)
        if fast <= 0.0 or slow <= 0.0:
            return 0
        return 1 if fast > slow else (-1 if fast < slow else 0)

    def quantity(self, entry: float, stop_distance: float):
        """Risk this rule's share of equity against the stop.

        **Was five lines of arithmetic here and five more in `impulse`.** Both
        computed `risk * equity / stop_distance`, which is the shared path
        without the tick conversion, the venue's volume grid, or the
        allocation - so both sized against the whole account. Measured before
        switching: identical to within one volume step on 18 of 18
        equity/risk/stop combinations, and never larger, because the shared
        path only rounds down.

        The note that was here is still true and now lives where it applies to
        every rule: a quarter-of-equity notional cap binds on every FX trade
        and not as a limit - at a 21-pip stop on 10,000 of equity at 0.5% risk
        the budget asks for 23,810 units and the cap grants 2,273, 9.5% of it -
        so the stop would decide no size at all. A book-level notional limit
        belongs in `risk/`, and `promotion.Allocation` is where it went.
        """
        return quantity_for(self, stop_distance, price=entry)

    def _dispatch(self, side: int, price: float, vol: float, place) -> None:
        """Route an accepted signal by `config.entry`. See `_entry.py`.

        `place(side, price, vol, limit)` is the rule's own order placement;
        this decides whether it runs now, runs against a limit price, or waits
        for price to come back. An unknown style raises rather than falling
        back to market: a typo that quietly places a different kind of order
        than the operator asked for is worse than a desk that will not start.
        """
        style = self.config.entry
        if style == "edge":
            place(side, price, vol, None)
        elif style == "resting":
            self._rest(side, price, vol, place)
        elif style == "arrival":
            self._waiting.arm(trigger=price, side=side, now=self.clock.timestamp(), vol=vol)
            self.log.info(f"parked {side:+d} at {price:.5f}, waiting for arrival")
        else:
            raise ValueError(f"entry={style!r} is not a mechanism. Known: edge, resting, arrival.")

    def _rest(self, side: int, price: float, vol: float, place) -> None:
        """Leave a limit at the signal price, pushed clear where it must be."""
        stop = price - side * self.config.stop_vol * vol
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
            refusal(self, rule="bands", why="no_room_to_rest", side=side)
            return
        place(side, at, vol, at)

    def _serve_arrival(self, bar, place) -> bool:
        """Serve a parked wait. True when it was handled and no fresh scan runs.

        Expiry, then arrival, then the witnesses - in that order, so a stale
        trigger cannot fire on the bar it expires.
        """
        wait = self._waiting
        if not wait.armed:
            return False
        side, trigger, vol = wait.side, wait.trigger, wait.vol
        close = float(bar.close)
        if not wait.reached(close, now=self.clock.timestamp()):
            if wait.dropped:
                self.log.info(f"dropped the wait: {wait.dropped}")
                wait.dropped = ""
            return True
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
            return True
        wait.forget("confirmed")
        wait.dropped = ""
        place(side, close, vol, None)
        return True

    def _enter(self, side: int, price: float, atr: float, limit: float | None = None) -> None:
        """Place the entry, and protect it as soon as there is something to protect.

        `limit` is the resting price when `config.entry` is `resting`, and
        `None` for the two styles that place at market. The geometry is
        measured from the price the entry will actually fill at, which is the
        limit when there is one - measuring a resting entry's stop from the
        signal bar's close would put it a tick off on every fill.
        """
        reach = self.config.stop_vol * atr
        qty = self.quantity(price, reach)
        if qty is None:
            self.log.info(f"no size at {price} with a {reach:.5f} stop")
            refusal(self, rule="bands", why="unsized", side=side, stop=reach)
            return
        tags = decision(
            self,
            rule="bands",
            side=side,
            stop_distance=reach,
            stop_vol=float(self.config.stop_vol),
            mode=self.config.mode,
            knn_agrees=agreement(self.knn.value if self.knn else math.nan, side),
        )
        if limit is None:
            entry = self.order_factory.market(
                instrument_id=self.config.instrument_id,
                order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
                quantity=qty,
                tags=tags,
            )
        else:
            entry = self.order_factory.limit(
                instrument_id=self.config.instrument_id,
                order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
                quantity=qty,
                price=self.instrument.make_price(limit),
                time_in_force=TimeInForce.GTC,
                post_only=True,
                tags=tags,
            )
        stop = price - side * reach
        # **One submission, entry and stop together.** The venue turns this
        # into a single MT5 request with `sl` on the entry, so the broker holds
        # a stop from the moment it holds an order - including for a resting
        # limit, which is why `_entry.Pending` is no longer needed here.
        protect = submit_protected(self, entry=entry, side=side, qty=qty, stop=stop)
        if protect is None:
            return
        self._trailing.hold(order_id=protect.client_order_id, at=stop, offset=reach, side=side)
        where = "rest" if limit is not None else "turn"
        self.log.info(
            f"{self.config.mode} {where} {side:+d} at {limit if limit is not None else price}, "
            f"stop {stop:.5f} trailing {reach:.5f}, qty {qty}"
        )

    def on_order_rejected(self, event) -> None:
        abandon(self, event)

    def on_order_denied(self, event) -> None:
        abandon(self, event)

    def on_position_opened(self, event: PositionOpened) -> None:
        self._fit(event)

    def on_position_changed(self, event: PositionChanged) -> None:
        self._fit(event)

    def _fit(self, event: PositionOpened | PositionChanged) -> None:
        position = self.cache.position(event.position_id)
        if position is not None and position.is_open:
            fit_exits(self, position)

    def on_stop(self) -> None:
        # A deploy is a stop: positions and their stops stay with the venue, and the
        # restarted node re-attaches to them. Only waiting entries are cancelled.
        stand_down(self, self.config.instrument_id)
