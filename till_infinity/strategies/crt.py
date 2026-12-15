"""Candle range theory: a box, a sweep that closes back inside it, a target.

Candle 1 is the box - high, low, 50% mid. Candle 2 takes out one edge and
closes back inside, which is the entry; the targets are the mid and then the
far edge. A candle 2 closing *beyond* the edge is continuation and is refused.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import (
    OrderDenied,
    OrderRejected,
    PositionClosed,
    PositionOpened,
)
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from ..indicators.pivots import SESSION_HOURS, session_of
from ..indicators.turns import TurningPoints
from ._activity import Activity
from ._exit import Trailing, advance, advance_to, submit_protected
from ._record import decision, guarded, refusal
from ._sizing import quantity_for

#: What a probe reads to tell a quiet rule from a broken one. `swept` counts
#: pokes past an edge, `reclaimed` the ones that closed back inside, and
#: `filtered` every setup a gate then declined.
COUNTS: tuple[str, ...] = (
    "boxes",
    "swept",
    "closed_outside",
    "both_edges",
    "reclaimed",
    "filtered",
    "entries",
    "tp1",
    "tp2",
    "stale",
)


@dataclass(frozen=True, slots=True)
class Box:
    """Candle 1 read as a range: two edges and the equilibrium between them."""

    high: float
    low: float
    #: Which candle this is, so one box yields at most one entry. A 4h box
    #: swept on sixteen 15m bars is one setup, not sixteen.
    key: int = 0

    @property
    def mid(self) -> float:
        return 0.5 * (self.high + self.low)

    @property
    def height(self) -> float:
        return self.high - self.low


class CrtConfig(StrategyConfig, frozen=True):
    """Every parameter as a typed field, and every filter off by default.

    `instrument_id` and `bar_type` carry no default so `unfed()` can report a
    rule it cannot feed.
    """

    instrument_id: InstrumentId
    bar_type: BarType
    trade_size: Decimal
    #: Which directions to take. The rule is symmetric: a sweep of the low
    #: aims up at the high, a sweep of the high aims down at the low.
    sides: str = "both"
    #: The clock the box is read from, `None` meaning the entry clock's own
    #: previous bar. Set it for the usual reading - a 4h or daily box with the
    #: sweep seen on 15m - and it must be slower than `bar_type`.
    range_bar_type: BarType | None = None
    #: A candle purging both edges and closing inside names no direction, so
    #: the default refuses it. "deeper" aims away from the further purge.
    outside: str = "refuse"
    atr_len: int = 14

    #: Least depth past the edge, in ATR, for a poke to count as a sweep. 0
    #: takes any pierce, one tick included.
    least_sweep_atr: float = 0.0
    #: Least box height, in the **entry clock's** ATR. 0 accepts any box,
    #: including one narrower than the spread.
    least_range_atr: float = 0.0
    #: How far past the edge the reclaiming close may still sit, in ATR. **0
    #: is the definition**: a close beyond the edge is continuation, and a
    #: tolerance admits some of exactly what the rule means to refuse.
    tolerance_atr: float = 0.0
    #: Demand the sweep close back past the mid rather than merely inside.
    past_mid: bool = False
    #: Sessions whose bars may fire, comma-separated from
    #: `pivots.SESSION_HOURS` and read off the bar's close. Empty takes all.
    sessions: str = ""
    #: The swept edge must come within this many ATR of a confirmed pivot. 0
    #: is off; a positive value refuses everything until `left`/`right` bars
    #: of pivot warmup have passed, which reads like a rule with no setups.
    at_level_atr: float = 0.0
    left: int = 3
    right: int = 3

    #: Buffer beyond the sweep's own extreme, in ATR. **The stop is
    #: structural**: the extreme the sweep reached is the price that says the
    #: reclaim failed, so a stop inside it is a stop inside the evidence.
    stop_buffer_atr: float = 0.25
    #: Fallback stop, used only when the sweep's extreme gives no distance.
    stop_atr: float = 1.5
    max_stop_atr: float = 3.0
    #: Fraction taken at the mid, the rest running to the far edge. A sweep
    #: that already closed past the mid has no first target and goes whole.
    first_share: float = 0.5
    #: Entry-clock bars after entry within which the far edge must be
    #: reached, matching the three candles the measured definition allows.
    #: **On a slower box this is the wrong unit**: 3 bars of 15m against a 4h
    #: box left 3 of 248 trades reaching the edge and 144 timing out.
    distribute_within: int = 3
    #: Trail distance and arming distance in ATR, applied every bar. 0 leaves
    #: the stop where entry put it until the mid is reached.
    trail_atr: float = 0.0
    arm_atr: float = 0.0
    #: Move the stop to the mid once price has traded through it.
    trail_to_mid: bool = True

    allocation: float = 1.0
    #: Fraction of the allocation to risk per trade, against the stop. 0 would mean the
    #: flat `trade_size`, which the node sets to one unit of anything ($1 of EURUSD,
    #: $44,000 of R_75), so the default is the same 0.5% as `bands` and `zones`.
    risk: float = 0.005
    vol_ratio: float = 0.0
    volume_ratio: float = 0.0
    activity_span: int = 100


class Crt(Strategy):
    """Enter on the close that reclaims a swept edge; aim at the mid, then the far edge.

    The sweep is read on the entry clock; the box is the previous bar there, or
    the last closed bar of `range_bar_type`. One box yields at most one entry.
    """

    def __init__(self, config: CrtConfig) -> None:
        super().__init__(config)
        if config.sides not in ("both", "long", "short"):
            raise ValueError(f"sides={config.sides!r}: both, long or short")
        if config.outside not in ("refuse", "deeper"):
            raise ValueError(f"outside={config.outside!r}: refuse or deeper")
        if not 0.0 < config.first_share <= 1.0:
            raise ValueError(f"first_share={config.first_share!r}: a fraction above zero")
        if config.distribute_within < 0:
            raise ValueError(f"distribute_within={config.distribute_within}: cannot be negative")
        for name in (
            "least_sweep_atr",
            "least_range_atr",
            "tolerance_atr",
            "at_level_atr",
            "stop_buffer_atr",
            "trail_atr",
            "arm_atr",
        ):
            if float(getattr(config, name)) < 0.0:
                raise ValueError(f"{name}={getattr(config, name)!r}: cannot be negative")
        if config.stop_atr <= 0.0 or config.max_stop_atr <= 0.0:
            raise ValueError("stop_atr and max_stop_atr must be positive")
        # **A box that never arrives is a rule with no setups.** The slower
        # clock's bars are what refresh the box, so naming the entry clock
        # there would leave it empty for a whole run and read as a dead rule.
        if config.range_bar_type is not None and config.range_bar_type == config.bar_type:
            raise ValueError("range_bar_type must be a slower clock than bar_type")
        self._sessions = frozenset(s.strip() for s in config.sessions.split(",") if s.strip())
        unknown = self._sessions - set(SESSION_HOURS)
        if unknown:
            raise ValueError(f"sessions={sorted(unknown)}: not in pivots.SESSION_HOURS")
        self.atr = AverageTrueRange(config.atr_len)
        self.turns = (
            TurningPoints(left=config.left, right=config.right)
            if config.at_level_atr > 0.0
            else None
        )
        self.activity = Activity(
            vol_ratio=config.vol_ratio,
            volume_ratio=config.volume_ratio,
            span=config.activity_span,
        )
        self.counts: dict[str, int] = dict.fromkeys(COUNTS, 0)
        self.instrument = None
        #: The box in force, the entry clock's last bar, and how many of each
        #: have been seen - those counts are the keys that dedupe a box.
        self._box: Box | None = None
        self._previous: Box | None = None
        self._boxed = 0
        self._seen = 0
        self._counted = -1
        self._taken = -1
        #: The live trade: its side, the box's mid, and its two targets.
        self._side = 0
        self._mid = math.nan
        self._tp1 = math.nan
        self._tp2 = math.nan
        self._took_first = False
        self._since_entry = 0
        self._position_id = None
        self._trailing = Trailing()

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        self.register_indicator_for_bars(self.config.bar_type, self.atr)
        if self.turns is not None:
            self.register_indicator_for_bars(self.config.bar_type, self.turns)
        if self.config.range_bar_type is not None:
            self.subscribe_bars(self.config.range_bar_type)
        self.subscribe_bars(self.config.bar_type)
        self.log.info(
            f"crt sides={self.config.sides} box={self.config.range_bar_type or 'previous bar'} "
            f"on {self.config.instrument_id}"
        )

    @guarded
    def on_bar(self, bar: Bar) -> None:
        """One handler for both clocks; the bar type says which this is."""
        if bar.is_revision:
            return
        if bar.bar_type != self.config.bar_type:
            if bar.bar_type == self.config.range_bar_type:
                self._boxed += 1
                self._box = Box(high=float(bar.high), low=float(bar.low), key=self._boxed)
            return
        if self._side:
            self._manage(bar)
        self.activity.observe(
            high=float(bar.high),
            low=float(bar.low),
            close=float(bar.close),
            volume=float(bar.volume),
        )
        self._seen += 1
        here = Box(high=float(bar.high), low=float(bar.low), key=self._seen)
        box = self._box if self.config.range_bar_type is not None else self._previous
        if box is not None and self.atr.initialized and not self._side:
            self._judge(bar, box, float(self.atr.value))
        self._previous = here

    def _judge(self, bar: Bar, box: Box, atr: float) -> None:
        """Did this bar sweep an edge of the box and close back inside it?"""
        if box.key != self._counted:
            self._counted = box.key
            self.counts["boxes"] += 1
        if box.key == self._taken or box.height <= 0.0 or atr <= 0.0:
            return
        side = self._reclaimed(bar, box, atr)
        if side is None:
            return
        self.counts["reclaimed"] += 1
        declined = self._gates(bar, side, box, atr)
        if declined:
            self._refuse(declined, side)
            return
        self._enter(bar, side, box, atr)

    def _reclaimed(self, bar: Bar, box: Box, atr: float) -> int | None:
        """Which way a sweep of this box reclaimed its edge, if one did.

        **The reclaim is the whole rule.** A bar that pokes past an edge and
        closes beyond it is continuation, and counting it here would turn a
        reversal rule into a breakout one.
        """
        close = float(bar.close)
        depth = self.config.least_sweep_atr * atr
        down = float(bar.low) < box.low - depth
        up = float(bar.high) > box.high + depth
        if not (up or down):
            return None
        self.counts["swept"] += 1
        if box.height < self.config.least_range_atr * atr:
            self._refuse("box_too_small", 0)
            return None
        tolerance = self.config.tolerance_atr * atr
        kept_down = down and box.low - tolerance <= close <= box.high
        kept_up = up and box.low <= close <= box.high + tolerance
        if not (kept_down or kept_up):
            self.counts["closed_outside"] += 1
            self._refuse("closed_outside", 1 if down else -1)
            return None
        if kept_down and kept_up:
            self.counts["both_edges"] += 1
            if self.config.outside != "deeper":
                self._refuse("both_edges", 0)
                return None
            kept_up = (float(bar.high) - box.high) >= (box.low - float(bar.low))
            kept_down = not kept_up
        return 1 if kept_down else -1

    def _gates(self, bar: Bar, side: int, box: Box, atr: float) -> str:
        """Which optional filter declined this setup, or "" when none did."""
        if (self.config.sides == "long" and side < 0) or (
            self.config.sides == "short" and side > 0
        ):
            return "side_closed"
        if self.config.past_mid and side * (float(bar.close) - box.mid) < 0.0:
            return "short_of_mid"
        if not self._in_session(bar):
            return "out_of_session"
        edge = float(bar.low) if side > 0 else float(bar.high)
        if not self._at_level(edge, side, atr):
            return "not_at_a_level"
        if not self.activity.admits():
            return "too_quiet"
        return ""

    def _in_session(self, bar: Bar) -> bool:
        """Whether the sweep's close falls in a session this rule may trade."""
        if not self._sessions:
            return True
        return session_of(bar.ts_event / 1e9) in self._sessions

    def _at_level(self, edge: float, side: int, atr: float) -> bool:
        """Whether the swept extreme reached a confirmed pivot on this clock.

        A pivot is published `right` bars late, so nothing read here is
        lookahead; with no pivot yet the gate refuses rather than passes.
        """
        if self.turns is None:
            return True
        if not self.turns.initialized:
            return False
        swings = self.turns.swings
        pool = (
            (swings.last_low, swings.prev_low) if side > 0 else (swings.last_high, swings.prev_high)
        )
        near = self.config.at_level_atr * atr
        return any(not math.isnan(p) and abs(edge - p) <= near for p in pool)

    def _refuse(self, why: str, side: int, **extra: object) -> None:
        self.counts["filtered"] += 1
        refusal(self, rule="crt", why=why, side=side, **extra)

    @staticmethod
    def _plan(
        side: int, close: float, edge: float, box: Box, buffer_: float
    ) -> tuple[float, float, float]:
        """The trade's three prices: the stop, the mid to take, the far edge.

        The mid comes back as `nan` when the reclaiming close is already past
        it, which is 0.341 of reclaims over eight feeds and clocks: there is
        then no first target and the whole position runs to the far edge.
        """
        stop = edge - buffer_ if side > 0 else edge + buffer_
        first = box.mid if side * (box.mid - close) > 0.0 else math.nan
        return stop, first, (box.high if side > 0 else box.low)

    def _enter(self, bar: Bar, side: int, box: Box, atr: float) -> None:
        """Size, refuse or submit. Nothing reaches the venue before the size."""
        close = float(bar.close)
        edge = float(bar.low) if side > 0 else float(bar.high)
        buffer_ = self.config.stop_buffer_atr * atr
        stop, first, target = self._plan(side, close, edge, box, buffer_)
        distance = abs(close - stop)
        if distance <= 0.0:
            distance = self.config.stop_atr * atr
            stop = close - side * distance
        if distance > self.config.max_stop_atr * atr:
            self._refuse("stop_too_wide", side, stop_vol=distance / atr)
            return
        if side * (target - close) <= 0.0:
            self._refuse("no_target", side)
            return
        qty = quantity_for(self, distance)
        if qty is None:
            return
        swept = box.low if side > 0 else box.high
        tags = decision(
            self,
            rule="crt",
            side=side,
            stop_distance=distance,
            stop_vol=distance / atr,
            level=swept,
            why="sweep_down" if side > 0 else "sweep_up",
            depth=round(abs(edge - swept) / atr, 3),
            close_loc=round(abs(close - swept) / box.height, 3),
        )
        entry = self.order_factory.market(
            instrument_id=self.config.instrument_id,
            order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
            quantity=qty,
            tags=tags,
        )
        protect = submit_protected(self, entry=entry, side=side, qty=qty, stop=stop)
        if protect is None:
            return
        self._trailing.hold(
            order_id=protect.client_order_id,
            at=stop,
            offset=max(self.config.trail_atr * atr, distance),
            side=side,
            entry=close,
            arm=self.config.arm_atr * atr,
        )
        self._side = side
        self._mid = box.mid
        self._tp1 = first
        self._tp2 = target
        self._took_first = math.isnan(self._tp1)
        self._since_entry = 0
        self._taken = box.key
        self.counts["entries"] += 1
        self.log.info(
            f"crt {side:+d} at {close:.5f} on a sweep to {edge:.5f}, stop {stop:.5f}, "
            f"mid {self._mid:.5f}, edge {self._tp2:.5f}"
        )

    def _manage(self, bar: Bar) -> None:
        """Take the mid, trail to it, take the far edge - or leave it stale."""
        side = self._side
        high, low, close = float(bar.high), float(bar.low), float(bar.close)
        self._since_entry += 1
        reached = (high >= self._mid) if side > 0 else (low <= self._mid)
        if not self._took_first and reached:
            # Taken at this close rather than at the mid: a market order on the
            # bar that reached it, not a limit resting there.
            self._take(self.config.first_share, "tp1")
            self._took_first = True
        # **A tick clear of the close, not merely past the mid.** A stop at the
        # market is rejected by the venue, and a mid that rounds onto the close
        # is at the market: 9 of 2,900 trades before this was a tick.
        tick = float(self.instrument.price_increment)
        if self.config.trail_to_mid and side * (close - self._mid) > tick:
            advance_to(self, self._trailing, self._mid, close)
        if self.config.trail_atr > 0.0:
            advance(self, self._trailing, close)
        if (high >= self._tp2) if side > 0 else (low <= self._tp2):
            self._take(1.0, "tp2")
            return
        if self.config.distribute_within and self._since_entry >= self.config.distribute_within:
            self._take(1.0, "stale")

    def _take(self, share: float, why: str) -> None:
        """Close `share` of the position, or all of it at 1.0."""
        if self._position_id is None:
            return
        position = self.cache.position(self._position_id)
        if position is None or position.is_closed:
            self._clear_trade()
            return
        self.counts[why] = self.counts.get(why, 0) + 1
        if share >= 1.0:
            # Tagged, because the exit reason is only recoverable from the
            # closing order's tags: `_record` has no row of its own.
            self.close_position(position, tags=["rule=crt", f"why={why}"])
            self.log.info(f"crt {why}: closed the rest of {self._position_id}")
            self._clear_trade()
            return
        part = self.instrument.make_qty(float(position.quantity) * share)
        if float(part) <= 0.0:
            return
        # **`close_position` takes no quantity**, so a partial is a reduce-only
        # market order - and under HEDGING it must name the position it
        # reduces, or the venue refuses it for increasing one.
        self.submit_order(
            self.order_factory.market(
                instrument_id=self.config.instrument_id,
                order_side=OrderSide.SELL if self._side > 0 else OrderSide.BUY,
                quantity=part,
                reduce_only=True,
                tags=["rule=crt", f"why={why}"],
            ),
            position_id=position.id,
        )
        self.log.info(f"crt {why}: took {part} of {position.quantity}")

    def _clear_trade(self) -> None:
        self._side = 0
        self._mid = math.nan
        self._tp1 = math.nan
        self._tp2 = math.nan
        self._took_first = False
        self._since_entry = 0
        self._position_id = None

    def on_position_opened(self, event: PositionOpened) -> None:
        """Keep the id, because a partial close has to name its position."""
        self._position_id = event.position_id

    def on_position_closed(self, event: PositionClosed) -> None:
        """A stop or a target took the rest: the trade is over either way."""
        if event.position_id == self._position_id:
            self._clear_trade()

    def on_order_denied(self, event: OrderDenied) -> None:
        """A refused entry opens nothing, so the rule must stand down.

        **Measured:** a size under the venue's minimum denied the entry, and
        without this the rule waited for a fill that never came and took no
        further setup - 1 entry in 10,311 bars, reading as a dead rule.
        """
        if self._position_id is None:
            self.log.warning(f"crt entry refused, standing down: {event.reason}")
            self._clear_trade()
            self._trailing.forget()

    def on_order_rejected(self, event: OrderRejected) -> None:
        """The venue refused it. Same stand-down as a denial."""
        self.on_order_denied(event)

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)

    def on_reset(self) -> None:
        self.activity.reset()
        self._clear_trade()
        self._trailing.forget()
        self._box = None
        self._previous = None
        self._boxed = 0
        self._seen = 0
        self._counted = -1
        self._taken = -1
        self.counts = dict.fromkeys(COUNTS, 0)
