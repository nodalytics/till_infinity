"""Trade with informed flow while returns persist: a Hurst regime and a VPIN side.

Ported from the Hurst/VPIN tutorial for `nautilus_trader` `develop` (Rust only)
to 1.231 Python. What changed and why: `quant-research` `research/docs/hurst-vpin.md`.
"""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Any

import pandas as pd
from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import BarAggregation, OrderSide
from nautilus_trader.model.events import (
    OrderDenied,
    OrderRejected,
    PositionChanged,
    PositionClosed,
    PositionOpened,
)
from nautilus_trader.model.identifiers import InstrumentId, PositionId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.indicators.hurst import LAGS, RescaledRange
from till_infinity.indicators.vpin import Vpin

from .._exit import submit_protected, working
from .._record import decision, guarded, refusal
from .._sizing import quantity_for
from .._spot import close
from . import _nfi
from ._nfi import flatten as _nfi_flatten

RULE = "hurst_vpin"

COUNTS: tuple[str, ...] = (
    "bars",
    "cold",
    "no_flow",
    "calm",
    "balanced",
    "unsized",
    "entries",
    "regime_exits",
    "timeouts",
    "naked",
)


class HurstVpinConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    #: The Hurst clock. The tutorial's is a `VALUE` bar, which also sets the bucket.
    bar_type: BarType
    trade_size: Decimal = Decimal(0)
    hurst_window: int = 128
    hurst_lags: tuple[int, ...] = LAGS
    hurst_enter: float = 0.55
    hurst_exit: float = 0.50
    #: Gate on `RescaledRange.corrected`, which reads 0.5 on noise. False gates
    #: the raw R/S as the tutorial does, where 0.55 passes 90% of noise windows.
    hurst_corrected: bool = True
    vpin_window: int = 50
    vpin_threshold: float = 0.30
    #: Quote-currency notional per VPIN bucket; 0 takes a `VALUE` bar's step.
    bucket_value: float = 0.0
    #: Size from zero at VPIN's random-sign floor to full at `vpin_threshold`.
    #: False is the tutorial's hard gate: full size at the threshold, none below.
    vpin_ramp: bool = True
    max_holding_secs: int = 3600
    atr_span: int = 14
    #: Volatility units from entry to the venue-held stop the tutorial does not have.
    stop_vol: float = 3.0
    risk: float = 0.005
    allocation: float = 1.0


def bucket_for(config: HurstVpinConfig) -> float:
    """The VPIN bucket notional, or 0.0 where neither the config nor the bar names one."""
    if config.bucket_value > 0.0:
        return float(config.bucket_value)
    spec = config.bar_type.spec
    return float(spec.step) if spec.aggregation == BarAggregation.VALUE else 0.0


class HurstVpin(Strategy):
    def __init__(self, config: HurstVpinConfig) -> None:
        super().__init__(config)
        if config.hurst_exit > config.hurst_enter:
            raise ValueError(
                f"hurst_exit {config.hurst_exit} above hurst_enter {config.hurst_enter} "
                "would close every position on the bar after it opened"
            )
        if config.stop_vol <= 0.0:
            raise ValueError(f"stop_vol must be positive, got {config.stop_vol}")
        self.hurst = RescaledRange(config.hurst_window, config.hurst_lags)
        self.atr = AverageTrueRange(config.atr_span)
        self.vpin: Vpin | None = None
        self.instrument = None
        self.counts: dict[str, int] = dict.fromkeys(COUNTS, 0)
        self.held: PositionId | None = None
        #: The stop leg of the held position. A stop's `position_id` is unset until
        #: it fills, so it cannot be found from the position.
        self.stop_id: Any = None
        #: The bar waiting for its closing trade to reach VPIN: (close, regime).
        self.pending: tuple[float, float] | None = None
        self._warned_no_flow = False

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        bucket = bucket_for(self.config)
        if bucket <= 0.0:
            self.log.error(f"{RULE} needs bucket_value or a VALUE bar, got {self.config.bar_type}")
            refusal(self, rule=RULE, why="no_bucket_value")
            self.stop()
            return
        self.vpin = Vpin(bucket, self.config.vpin_window)
        self.register_indicator_for_trade_ticks(self.config.instrument_id, self.vpin)
        self.subscribe_trade_ticks(self.config.instrument_id)
        for indicator in (self.hurst, self.atr):
            self.register_indicator_for_bars(self.config.bar_type, indicator)
        self.subscribe_bars(self.config.bar_type)

    # ---------------------------------------------------------------- the reads

    def regime(self) -> float:
        return self.hurst.corrected if self.config.hurst_corrected else self.hurst.value

    @staticmethod
    def weight(vpin: float, floor: float, threshold: float, ramp: bool) -> float:
        """The share of full size the flow earns, in [0, 1]."""
        if math.isnan(vpin):
            return 0.0
        if not ramp:
            return 1.0 if vpin >= threshold else 0.0
        if vpin <= floor:
            return 0.0
        if threshold <= floor:
            return 1.0
        return min(1.0, (vpin - floor) / (threshold - floor))

    # ---------------------------------------------------------------- decisions

    @guarded
    def on_bar(self, bar: Bar) -> None:
        if bar.bar_type != self.config.bar_type or self.vpin is None:
            return
        self.counts["bars"] += 1
        if not (self.hurst.initialized and self.atr.initialized):
            self.counts["cold"] += 1
            return
        regime = self.regime()
        position = self._open_position()
        if position is not None:
            if regime < self.config.hurst_exit:
                self.counts["regime_exits"] += 1
                self._flatten(position, f"regime {regime:.3f} below {self.config.hurst_exit}")
            return
        if not self.vpin.initialized:
            self._no_flow()
            return
        if regime < self.config.hurst_enter:
            self.counts["calm"] += 1
            return
        self.pending = (float(bar.close), regime)

    @guarded
    def on_trade_tick(self, _tick: Any) -> None:
        """Decide on the first trade after a bar, never in `on_bar`.

        The aggregator sees a trade at priority 5, so the trade that closes a
        bar reaches `on_bar` before it reaches VPIN. `test_the_bucket_is_the_bar`.
        """
        if self.pending is None or self.vpin is None:
            return
        (close, regime), self.pending = self.pending, None
        if self._open_position() is None:
            self._decide(close, regime)

    def _decide(self, close: float, regime: float) -> None:
        assert self.vpin is not None
        cfg = self.config
        weight = self.weight(self.vpin.value, self.vpin.floor, cfg.vpin_threshold, cfg.vpin_ramp)
        side = 1 if self.vpin.signed > 0.0 else (-1 if self.vpin.signed < 0.0 else 0)
        if weight <= 0.0 or side == 0:
            self.counts["balanced"] += 1
            return
        self._enter(side, weight, close, regime)

    def _no_flow(self) -> None:
        """A venue that publishes no aggressor side leaves VPIN cold forever. Say so once."""
        self.counts["no_flow"] += 1
        if self._warned_no_flow or self.vpin is None or self.vpin.buckets > 0:
            return
        self._warned_no_flow = True
        self.log.warning(f"{RULE}: Hurst is warm and no signed trade has arrived")
        refusal(self, rule=RULE, why="no_aggressor_flow", unsigned=self.vpin.unsigned)

    def _open_position(self) -> Any:
        position = self.cache.position(self.held) if self.held is not None else None
        if position is None or position.is_closed:
            self.held = None
            return None
        return position

    def _enter(self, side: int, weight: float, price: float, regime: float) -> None:
        distance = self.config.stop_vol * float(self.atr.value)
        qty = self._scaled(weight, distance) if distance > 0.0 else None
        if qty is None:
            self.counts["unsized"] += 1
            self.log.info(f"{RULE} {side:+d} declined: no size for a {distance:.5f} stop")
            refusal(self, rule=RULE, why="unsized", side=side, stop=distance)
            return
        assert self.vpin is not None
        entry = self.order_factory.market(
            instrument_id=self.config.instrument_id,
            order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
            quantity=qty,
            tags=decision(
                self,
                rule=RULE,
                side=side,
                stop_distance=distance,
                stop_vol=float(self.config.stop_vol),
                hurst=regime,
                hurst_raw=float(self.hurst.value),
                vpin=float(self.vpin.value),
                vpin_floor=float(self.vpin.floor),
                vpin_signed=float(self.vpin.signed),
                weight=weight,
            ),
        )
        self.counts["entries"] += 1
        protect = submit_protected(
            self, entry=entry, side=side, qty=qty, stop=price - side * distance
        )
        if protect is None:
            return
        self.stop_id = protect.client_order_id
        self.log.info(f"{RULE} {side:+d} weight {weight:.2f} qty {qty} stop {distance:.5f} away")

    def _scaled(self, weight: float, distance: float) -> Any:
        """Full size for the stop, cut to `weight`. Only ever reduces."""
        full = quantity_for(self, distance)
        if full is None:
            return None
        cut = self.instrument.make_qty(full.as_double() * min(1.0, weight))
        return cut if cut.as_double() > 0.0 else None

    def _flatten(self, position: Any, why: str) -> None:
        """Cancel the position's stop, then close it by name, which is the close that reduces."""
        stop = self.cache.order(self.stop_id) if self.stop_id is not None else None
        if stop is not None and working(stop):
            self.cancel_order(stop)
        close(self, position, tags=[f"rule={RULE}", f"why={why}"])
        self.log.info(f"{RULE} closing {position.id}: {why}")

    # ------------------------------------------------------------------ events

    def _timer(self, position_id: PositionId) -> str:
        return f"{RULE}-hold-{position_id}"

    def on_position_opened(self, event: PositionOpened) -> None:
        self.held = event.position_id
        _nfi.changed(self, event)
        due = pd.Timestamp(event.ts_event + self.config.max_holding_secs * 1_000_000_000, tz="UTC")
        self.clock.set_time_alert(self._timer(event.position_id), due, self._held_too_long)

    def on_position_changed(self, event: PositionChanged) -> None:
        _nfi.changed(self, event)

    @guarded
    def _held_too_long(self, event: Any) -> None:
        position = self._open_position()
        if position is None or event.name != self._timer(position.id):
            return
        self.counts["timeouts"] += 1
        self._flatten(position, f"held {self.config.max_holding_secs}s")

    def on_position_closed(self, event: PositionClosed) -> None:
        name = self._timer(event.position_id)
        if name in self.clock.timer_names:
            self.clock.cancel_timer(name)
        if event.position_id == self.held:
            self.held = None
            self.stop_id = None

    @guarded
    def on_order_rejected(self, event: OrderRejected) -> None:
        self._refused(event.client_order_id, event.reason)

    @guarded
    def on_order_denied(self, event: OrderDenied) -> None:
        self._refused(event.client_order_id, event.reason)

    def _refused(self, order_id: Any, reason: str) -> None:
        """A refused stop leaves the position bare, so it is closed rather than run."""
        refusal(self, rule=RULE, why=f"order refused: {reason}")
        order = self.cache.order(order_id)
        if order is None or order.position_id is None:
            return
        position = self.cache.position(order.position_id)
        if position is None or position.is_closed:
            return
        self.counts["naked"] += 1
        self._flatten(position, f"stop refused: {reason}")

    def on_stop(self) -> None:
        self.log.info(f"{RULE} counts {self.counts}")
        _nfi_flatten(self)

    def on_reset(self) -> None:
        self.hurst.reset()
        self.atr.reset()
        if self.vpin is not None:
            self.vpin.reset()
        self.counts = dict.fromkeys(COUNTS, 0)
        self.held = None
        self.stop_id = None
        self.pending = None
        self._warned_no_flow = False
