"""Each instrument's volatility state - calm, medium or high - against its own week.

The forecast is `RangeForecast` at a 4-hour half-life, in basis points of the close.
The label is its tercile among the same instrument's forecasts of the trailing 7 days,
bars before the current one only; no instrument is ranked against another. A rule
chooses its states with `TRADING_VOL_STATES_FOR_<RULE>`; this module never refuses.
"""

from __future__ import annotations

import json
import math
import os
from bisect import bisect_left, insort
from collections import deque
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from nautilus_trader.common.actor import Actor
from nautilus_trader.config import ActorConfig
from nautilus_trader.model.data import Bar, BarType

from ..facts.timeframes import seconds_of
from ..utils import topics
from .forecast import RangeForecast

STATES = ("calm", "medium", "high")
HALF_LIFE = timedelta(hours=4)
WINDOW = timedelta(days=7)
WARM = timedelta(days=1)

#: Cache key prefix. The entry is JSON `{"state", "bps", "bar_type", "ts"}`, and
#: `state` is None until the instrument has a day of bars.
KEY = "risk.vol_state."


def key(instrument_id: object) -> str:
    return f"{KEY}{instrument_id}"


def tercile(value: float, past: list[float]) -> str:
    """`value`'s tercile among `past`, which must be sorted and non-empty."""
    share = bisect_left(past, value) / len(past)
    return STATES[0] if share < 1 / 3 else STATES[2] if share >= 2 / 3 else STATES[1]


class State:
    """One instrument's forecast and label, folded one closed bar at a time."""

    def __init__(
        self,
        bar_seconds: float,
        *,
        half_life: timedelta = HALF_LIFE,
        window: timedelta = WINDOW,
        warm: timedelta = WARM,
    ) -> None:
        if bar_seconds <= 0:
            raise ValueError(f"bar_seconds={bar_seconds!r}: a state needs a time bar")
        bars = half_life.total_seconds() / bar_seconds
        self._forecast = RangeForecast(alpha=1.0 - 0.5 ** (1.0 / bars))
        self._window_ns = int(window.total_seconds() * 1e9)
        self._warm = math.ceil(warm.total_seconds() / bar_seconds)
        self._past: deque[tuple[int, float]] = deque()
        self._sorted: list[float] = []
        self.label: str | None = None
        self.bps = 0.0
        self.ts = -1

    def update(self, high: float, low: float, close: float, ts_ns: int) -> str | None:
        """Fold one bar; a bar at or before the last one is ignored. Returns the label."""
        if ts_ns <= self.ts or close <= 0.0:
            return self.label
        self.ts = ts_ns
        self.bps = 1e4 * self._forecast.update(high, low, close) / close
        while self._past and self._past[0][0] < ts_ns - self._window_ns:
            _, old = self._past.popleft()
            del self._sorted[bisect_left(self._sorted, old)]
        self.label = tercile(self.bps, self._sorted) if len(self._past) >= self._warm else None
        self._past.append((ts_ns, self.bps))
        insort(self._sorted, self.bps)
        return self.label


def states_for(rule: str, environ: Mapping[str, str] | None = None) -> frozenset[str] | None:
    """The states `rule` trades in, or None for all of them. A misspelt state raises."""
    raw = (os.environ if environ is None else environ).get(
        f"TRADING_VOL_STATES_FOR_{rule.upper()}", ""
    )
    names = {name.strip().lower() for name in raw.split(",") if name.strip()}
    if not names:
        return None
    if unknown := names - set(STATES):
        raise ValueError(
            f"TRADING_VOL_STATES_FOR_{rule.upper()} names {sorted(unknown)}; "
            f"the states are {', '.join(STATES)}"
        )
    return frozenset(names)


def refused(cache: Any, instrument_id: object, wanted: frozenset[str] | None) -> str | None:
    """Why an entry is outside the states a rule trades in, or None to admit it.

    A rule that names no states is never refused; one that does is refused until the
    instrument has a label.
    """
    if wanted is None:
        return None
    raw = cache.get(key(instrument_id))
    state = json.loads(raw)["state"] if raw else None
    if state in wanted:
        return None
    asked = ",".join(name for name in STATES if name in wanted)
    return f"volatility state is {state or 'not known yet'}, the rule trades {asked}"


class VolStateConfig(ActorConfig, frozen=True):
    """One bar type per instrument: two on one instrument would write one key twice."""

    bar_types: tuple[str, ...] = ()
    half_life_s: float = HALF_LIFE.total_seconds()
    window_s: float = WINDOW.total_seconds()
    warm_s: float = WARM.total_seconds()
    #: Request the trailing window on start, so a deploy is labelled at once.
    request_history: bool = True


class VolatilityState(Actor):
    """Labels each instrument on every closed bar; writes the cache, publishes changes."""

    def __init__(self, config: VolStateConfig) -> None:
        super().__init__(config)
        self._cfg = config
        self._states: dict[str, State] = {}
        self._spans: dict[str, float] = {}

    def on_start(self) -> None:
        for raw in self._cfg.bar_types:
            bar_type = BarType.from_str(raw)
            span = float(seconds_of(bar_type) or 0.0)
            if span <= 0:
                self.log.warning(f"volatility state skips {raw}: not a time bar")
                continue
            self._spans[str(bar_type)] = span
            self._states[str(bar_type)] = State(
                span,
                half_life=timedelta(seconds=self._cfg.half_life_s),
                window=timedelta(seconds=self._cfg.window_s),
                warm=timedelta(seconds=self._cfg.warm_s),
            )
            self.subscribe_bars(bar_type)
            if self._cfg.request_history:
                try:
                    start = self.clock.utc_now() - timedelta(seconds=self._cfg.window_s)
                    self.request_bars(bar_type, start=start)
                except Exception as exc:  # pragma: no cover - the transport's shapes
                    self.log.warning(f"could not request history for {raw}: {exc}")
        self.log.info(f"volatility state on {len(self._states)} instrument(s)")

    def on_historical_data(self, data: Any) -> None:
        for row in data if isinstance(data, (list, tuple)) else [data]:
            if isinstance(row, Bar):
                self.on_bar(row)

    def on_bar(self, bar: Bar) -> None:
        name = str(bar.bar_type)
        state = self._states.get(name)
        if state is None:
            return
        before = state.label
        label = state.update(float(bar.high), float(bar.low), float(bar.close), bar.ts_event)
        instrument = bar.bar_type.instrument_id
        self.cache.add(
            key(instrument),
            json.dumps(
                {"state": label, "bps": state.bps, "bar_type": name, "ts": state.ts}
            ).encode(),
        )
        # History replays a week of changes; only a bar this close to now is listed.
        if label == before or self.clock.timestamp_ns() - bar.ts_event > 2e9 * self._spans[name]:
            return
        self.log.info(
            f"volatility state {instrument}: {before or 'none'} -> {label or 'none'} "
            f"at {state.bps:.1f}bps"
        )
        payload = {"instrument": str(instrument), "state": label, "bps": state.bps}
        topics.publish(self, topics.VOL_STATE, payload)


__all__ = [
    "HALF_LIFE",
    "KEY",
    "STATES",
    "WARM",
    "WINDOW",
    "State",
    "VolStateConfig",
    "VolatilityState",
    "key",
    "refused",
    "states_for",
    "tercile",
]
