"""Trade the nearest-neighbours vote when it changes side; ATR stop at the venue.

`indicators/knn.NearestNeighbours` votes on the next close's direction from the
last `lags` log returns. A vote turning to +1 or -1 and holding `min_agree` bars
is one entry; an opposite entry closes and reverses. The stop trails; no target.
No edge has been measured for it.
"""

from __future__ import annotations

import math
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from ..indicators.knn import NearestNeighbours
from ..risk.overlap import signalled
from ._exit import Trailing, advance, held_side, stand_down, submit_protected
from ._record import closed, decision, guarded, refusal
from ._sizing import quantity_for
from ._warm import warm

RULE = "knn_vote"

#: A run of equal votes: the side and how many bars it has held, -1 when it was
#: already running at the first bar seen, so its start is unknown.
Run = tuple[int, int]


def step(run: Run | None, vote: int, min_agree: int) -> tuple[Run | None, int]:
    """The run after `vote`, and the side entered on this bar or 0.

    A 0 vote neither extends nor breaks a run, as a touch does not in `_cross`.
    The first vote seen enters nothing: a restart is not a change of side.
    """
    if vote == 0:
        return run, 0
    if run is None:
        return (vote, -1), 0
    side, length = run
    if vote != side:
        run = (vote, 1)
    elif length < 0:
        return run, 0
    else:
        run = (side, length + 1)
    return run, (vote if run[1] == min_agree else 0)


class KNNVoteConfig(StrategyConfig, frozen=True):
    """Every parameter as a typed field, so the node can fill it."""

    instrument_id: InstrumentId
    bar_type: BarType
    trade_size: Decimal
    #: The indicator's own parameters; see `indicators/knn.py`.
    source: str = "hlc3"
    lags: int = 3
    k: int = 5
    window: int = 1000
    #: Consecutive equal non-zero votes before the side is entered.
    min_agree: int = 1
    atr_len: int = 14
    stop_atr: Decimal = Decimal("1.5")
    trail_atr: Decimal = Decimal("1.0")
    #: Favourable move, in ATR, before the trail may come inside the declared stop.
    arm_atr: Decimal = Decimal("1.0")
    allocation: float = 1.0
    risk: float = 0.005
    #: Enough history to fill the neighbour window before the first live bar.
    warm_bars: int = 1_000


class KNNVote(Strategy):
    def __init__(self, config: KNNVoteConfig) -> None:
        if config.min_agree < 1:
            raise ValueError(f"min_agree={config.min_agree}: needs at least one vote")
        super().__init__(config)
        self.knn = NearestNeighbours(
            k=config.k, window=config.window, lags=config.lags, source=config.source
        )
        self.atr = AverageTrueRange(config.atr_len)
        self.instrument = None
        self._run: Run | None = None
        self._side = 0
        self._trailing = Trailing()

    def on_start(self) -> None:
        # `quantity_for` sizes from it.
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        for indicator in (self.knn, self.atr):
            self.register_indicator_for_bars(self.config.bar_type, indicator)
        self.subscribe_bars(self.config.bar_type)
        warm(self, self.config.bar_type, self.config.warm_bars)

    def on_position_closed(self, event) -> None:
        position = self.cache.position(event.position_id)
        if position is not None:
            closed(self, position, rule=RULE)

    @guarded
    def on_bar(self, bar: Bar) -> None:
        if not (self.knn.initialized and self.atr.initialized):
            return
        advance(self, self._trailing, float(bar.close))
        self._side = held_side(self, self.config.instrument_id, self._side)
        vote = 0 if math.isnan(self.knn.value) else int(self.knn.value)
        signalled(self.cache, self.config.instrument_id, vote, self.id, self.clock.timestamp_ns())
        self._run, side = step(self._run, vote, self.config.min_agree)
        if side:
            self._enter(bar, side)

    def _enter(self, bar: Bar, side: int) -> None:
        if self._side == side:
            return
        if self._side:
            # Hedging account: an opposite order would open beside the held one.
            self.close_all_positions(self.config.instrument_id)
            self._side = 0
        atr = float(self.atr.value)
        if atr <= 0.0:
            refusal(self, rule=RULE, why="no_range", side=side)
            return
        distance = float(self.config.stop_atr) * atr
        close = float(bar.close)
        stop = close - side * distance
        qty = quantity_for(self, distance)
        if qty is None:
            refusal(self, rule=RULE, why="unsized", side=side, stop=distance)
            return
        tags = decision(
            self,
            rule=RULE,
            side=side,
            stop_distance=distance,
            stop_vol=float(self.config.stop_atr),
            reason="vote_changed",
            agree=self.config.min_agree,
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
            offset=float(self.config.trail_atr) * atr,
            side=side,
            entry=close,
            arm=float(self.config.arm_atr) * atr,
        )
        self._side = side
        self.log.info(f"{RULE} {side:+d} at {close:.5f}, stop {stop:.5f}")

    def on_stop(self) -> None:
        stand_down(self, self.config.instrument_id)

    def on_reset(self) -> None:
        self.knn.reset()
        self.atr.reset()
        self._run = None
        self._side = 0
