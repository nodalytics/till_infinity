"""Trade what became of a break, where the outcome chooses the stop.

`indicators/turns.py` confirms the extrema, names the break and says what
became of it. This is the rule that acts on the verdict, in the shape of
`zones.py`: a frozen config, one `Strategy`, read top to bottom.

**The verdict is the indicator's, and briefly was not.** It was first written
as a `BreakWatch` a strategy owned, on the argument that "the break I am
watching" is a decision rather than a measurement. It is not: it is set on
every break, and a break is a function of the confirmed pivots and two
closes, so two watchers fed one series cannot disagree - 0 disagreements in
4,000 bars when that was finally tested. Keeping it here also hid a dead
branch that made `flip` unreachable.

**The three outcomes are different trades and the config picks which to
take.** Defaulting to `flip` alone is not a hedge - it is the only one of the
three whose risk the structure defines.

**The stop's nature follows the outcome, which is the whole reason this is one
rule and not three.** A flip stops the far side of the broken level, because
price returning to a level and holding it is a statement about where the rule
is wrong: if the level gives way the reason for the trade is gone, and that
distance is read off the structure rather than chosen. A trap has no such
level - its own docstring says the risk is undefined - so it stops at an ATR
multiple, and a `holding` entry is a breakout chase with the worst price of
the three and stops the same way. Sharing one stop rule between them would
quietly convert a structural stop into a chosen distance, which is the defect
`risk-vol-is-not-the-stop-distance` records.

A trade is **declined when the structural stop is further than
`max_stop_atr`**, rather than being tightened to fit. Tightening it would keep
the trade and throw away what made it worth taking: the stop and the reason
are the same fact here.

What this does not do, which is the same list the other rules carry: no
sizing (`trade_size` is flat, so the stop decides no size and `realised /
risk_money` is not an R), no session awareness and no duty-cycle control. It
has never seen a bar from the catalogue and nothing here claims an edge -
`turns.py` is a measurement whose P&L is unmeasured.
"""

from __future__ import annotations

from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.indicators.turns import TurningPoints, classify

from ._exit import Trailing, advance, submit_protected
from ._record import decision, guarded, refusal
from ._sizing import quantity_for

#: The outcomes this rule knows how to enter on. `holding` is the breakout
#: chase; it is here so the comparison can be made, not because it is good.
OUTCOMES = ("flip", "trap", "holding")


class BreakoutConfig(StrategyConfig, frozen=True):
    """Every parameter as a typed field."""

    instrument_id: InstrumentId
    bar_type: BarType
    trade_size: Decimal
    #: Which verdicts to enter on. One name, or several separated by commas.
    #: `flip` alone is the default because it is the only one whose stop the
    #: structure defines.
    outcomes: str = "flip"
    #: Bars either side of a bar for it to be a confirmed extreme. The lag is
    #: `right` bars and is the point: see `TurningPoints`.
    left: int = 3
    right: int = 3
    atr_len: int = 14
    #: How close to a broken level counts as back at it, in mean true range.
    #: Not optional and not zero: at zero a flip needs a close exactly on the
    #: level and never happens. Measured on 4,000 random-walk bars, flips go
    #: 40, 116, 205, 298 at 0.05, 0.25, 0.5, 1.0 while traps go 238 to 33.
    near: Decimal = Decimal("0.25")
    #: A flip's stop sits this far the *far* side of the broken level, so a
    #: wick through the level does not take a trade whose reason still holds.
    level_buffer_atr: Decimal = Decimal("0.25")
    #: A trap or a holding entry has no level to stop behind.
    stop_atr: Decimal = Decimal("1.5")
    trail_atr: Decimal = Decimal("1.0")
    #: Decline rather than tighten when the structural stop is wider than
    #: this. A tightened structural stop is a chosen distance wearing its name.
    max_stop_atr: Decimal = Decimal("3.0")
    #: Exit when the extremes turn against an open position.
    exit_on_turn: bool = True

    #: This rule's share of the account, from `node/promotion.Allocation.of`:
    #: 0.05 at the small rung, 1.0 at full, 0.0 for a rung that may not trade.
    #: **Sizing reads this and not the balance.** Seventeen rules each sizing
    #: against the full account authorise seventeen times the risk any one of
    #: them thinks it is taking.
    allocation: float = 1.0

    #: Fraction of the allocation to risk per trade, against the stop. 0 would mean the
    #: flat `trade_size`, which the node sets to one unit of anything ($1 of EURUSD,
    #: $44,000 of R_75), so the default is the same 0.5% as `bands` and `zones`.
    risk: float = 0.005


class Breakout(Strategy):
    """Enter on a break's verdict; let the venue hold the stop."""

    def __init__(self, config: BreakoutConfig) -> None:
        super().__init__(config)
        self.turns = TurningPoints(
            left=config.left, right=config.right, near=float(config.near), scale=config.atr_len
        )
        self.atr = AverageTrueRange(config.atr_len)
        self.instrument = None
        self._wanted = tuple(
            name for name in (s.strip() for s in config.outcomes.split(",")) if name in OUTCOMES
        )
        #: The side held, so an exit on a turn does not need the portfolio's
        #: view of a position that may not have filled yet.
        self._side = 0
        #: The stop the venue holds, and where this process last put it.
        self._trailing = Trailing()

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        if not self._wanted:
            # An empty set is a configuration error, not a quiet rule. The
            # same reading as `node/control.py`: refuse, and say so.
            self.log.error(f"no tradeable outcome in {self.config.outcomes!r}, wanted {OUTCOMES}")
            self.stop()
            return
        self.register_indicator_for_bars(self.config.bar_type, self.turns)
        self.register_indicator_for_bars(self.config.bar_type, self.atr)
        self.subscribe_bars(self.config.bar_type)
        self.log.info(f"breakout on {self._wanted}, lag {self.config.right} bars")

    @guarded
    def on_bar(self, bar: Bar) -> None:
        # Tightened before the bar is used for anything else.
        advance(self, self._trailing, float(bar.close))
        if not self.turns.initialized or not self.atr.initialized:
            return
        close = float(bar.close)

        flat = not self.portfolio.is_net_long(
            self.config.instrument_id
        ) and not self.portfolio.is_net_short(self.config.instrument_id)
        if not flat:
            self._manage(close)
            return
        self._side = 0

        # **The indicator follows the break whether or not this rule is flat**,
        # which is the second reason the watch does not belong here. A watch
        # owned by the strategy would only advance on bars the strategy read
        # to the end, so after a position closed the rule would be following
        # a break resolved while it was busy - a state that depends on its own
        # fill history rather than on the series.
        verdict = self.turns.outcome
        if verdict and verdict in self._wanted:
            self._enter(verdict, close)

    def _manage(self, close: float) -> None:
        """The exit that is not the venue's. The stop is held at the broker;
        this is only the signal turning against an open position."""
        if not self.config.exit_on_turn or self._side == 0:
            return
        turned = (self._side > 0 and self.turns.lower_low) or (
            self._side < 0 and self.turns.higher_high
        )
        if turned:
            self.log.info(f"extremes turned against {self._side:+d} at {close}, closing")
            self.close_all_positions(self.config.instrument_id)
            self._side = 0

    def _enter(self, verdict: str, close: float) -> None:
        """One bracket, whose stop the verdict chose.

        The direction is the trade's, not the break's. A trap is entered
        *against* the break that failed - that is what makes it a trap - so
        its side is the opposite of the one being watched, while a flip and a
        holding entry go with it.
        """
        atr = self.atr.value
        swings = self.turns.swings
        broke, level = swings.break_side, swings.break_level
        side = -broke if verdict == "trap" else broke
        if side == 0:
            return

        if verdict == "flip":
            # Read off the structure: the far side of the level it held.
            stop = level - side * float(self.config.level_buffer_atr) * atr
        else:
            stop = close - side * float(self.config.stop_atr) * atr

        distance = abs(close - stop)
        if distance > float(self.config.max_stop_atr) * atr:
            # Declined, not tightened. See the module docstring.
            self.log.info(
                f"{verdict} {side:+d} declined: stop {distance / atr:.2f} ATR "
                f"over {float(self.config.max_stop_atr):.2f}"
            )
            refusal(
                self,
                rule="breakout",
                why="stop_too_wide",
                side=side,
                atr_multiple=distance / atr,
                limit=float(self.config.max_stop_atr),
            )
            return
        if distance <= 0.0:
            self.log.info(f"{verdict} {side:+d} declined: price is already through the stop")
            refusal(self, rule="breakout", why="through_the_stop", side=side)
            return

        qty = quantity_for(self, distance)
        if qty is None:
            refusal(self, rule="breakout", why="unsized", side=side, stop=distance)
            return
        tags = decision(
            self,
            rule="breakout",
            side=side,
            stop_distance=distance,
            stop_vol=float(self.config.stop_atr),
            why=verdict,
            level=level,
        )
        entry = self.order_factory.market(
            instrument_id=self.config.instrument_id,
            order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
            quantity=qty,
            tags=tags,
        )
        # **`protective_legs`, not `bracket()`.** This rule called
        # `order_factory.bracket()` with a stop and no `sl_order_type`, and
        # `bracket()` requires a `tp_price` - which this rule does not have,
        # because a breakout verdict names a stop and no target. So every
        # entry raised `TypeError: Argument 'price' has incorrect type` from
        # inside the factory and the first verdict killed the run. It went
        # unnoticed because this is the one rule that is not a port, so no
        # existing test drove its entry path, and `_exit.protective_legs`
        # already says in its own docstring that `bracket()` needs a target
        # "these rules do not have".
        protect = submit_protected(self, entry=entry, side=side, qty=qty, stop=stop)
        if protect is None:
            return
        self._trailing.hold(
            order_id=protect.client_order_id,
            at=stop,
            offset=float(self.config.trail_atr) * atr,
            side=side,
        )
        self._side = side
        named = classify(self.turns.reading, broke > 0, broke < 0)
        self.log.info(
            f"{verdict} {side:+d} at {close:.5f}, level {level:.5f}, "
            f"stop {stop:.5f} ({distance / atr:.2f} ATR), {named or 'unordered'}"
        )

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)
