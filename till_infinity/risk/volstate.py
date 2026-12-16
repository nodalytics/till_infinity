"""Each instrument's market states: folded from its own bars, quotes and the calendar.

Volatility is the tercile of a 4h-half-life `RangeForecast` among the instrument's own
trailing 7 days; trend is `Fold().trend`; regime the variance ratio's. Session, cost and
calendar are read at the decision (`decision`). A rule chooses with
`TRADING_{VOL_STATES,TREND,REGIME,SESSIONS,COST,CALENDAR}_FOR_<RULE>`; this never refuses.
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

from ..facts.rollover import CURRENCIES, is_fx
from ..facts.structure import Fold
from ..facts.timeframes import seconds_of
from ..utils import commission, topics, variance_ratio
from .forecast import RangeForecast
from .releases import Releases
from .releasing import rows_of

STATES = ("calm", "medium", "high")
#: Trend relative to the order's side: `with` is a buy in an uptrend or a sell in a downtrend.
TRENDS = ("with", "against", "none")
REGIMES = variance_ratio.REGIMES
HALF_LIFE = timedelta(hours=4)
WINDOW = timedelta(days=7)
WARM = timedelta(days=1)

#: Cache key prefix. The entry is JSON `{"state", "bps", "trend", "regime", "spread",
#: "bar_type", "ts"}`. `state` is None until a day of bars, `regime` until 200 returns,
#: `spread` (the typical, in price) until `WARM_QUOTES` samples; `trend` 0 is none yet.
KEY = "risk.vol_state."
#: The calendar's important releases as JSON `[[when_s, code], ...]`, one for every feed.
CALENDAR_KEY = "risk.vol_state.calendar"

#: UTC hour each session starts, each running to the next. London and New York match
#: `indicators.pivots.SESSION_HOURS`, the overlap `node.evaluate.breakdown.OVERLAP_HOURS`.
SESSION_STARTS = (("asia", 0), ("london", 7), ("overlap", 13), ("new_york", 17), ("late", 21))
SESSIONS = tuple(name for name, _ in SESSION_STARTS)
METALS = frozenset({"xau", "xag", "xpt", "xpd"})

#: A spread at or above this multiple of the instrument's own median is `wide`.
WIDE = 2.0
COSTS = ("normal", "wide")
#: At most one spread sample a minute, so a burst of ticks cannot outvote a quiet hour.
SAMPLE = timedelta(minutes=1)
WARM_QUOTES = 20

#: `near` is inside `releases.PROFILE`'s measured reach: 2h before a release to 4h after.
CALENDARS = ("clear", "near")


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
        self._fold = Fold()
        self._regime = variance_ratio.Regime()
        self.label: str | None = None
        self.bps = 0.0
        self.ts = -1
        self.trend = 0
        self.regime: str | None = None

    def update(self, high: float, low: float, close: float, ts_ns: int) -> str | None:
        """Fold one bar; a bar at or before the last one is ignored. Returns the label."""
        if ts_ns <= self.ts or close <= 0.0:
            return self.label
        self.ts = ts_ns
        self._fold.update(high, low, close)
        self.trend = self._fold.trend
        self.regime = self._regime.update(close)
        self.bps = 1e4 * self._forecast.update(high, low, close) / close
        while self._past and self._past[0][0] < ts_ns - self._window_ns:
            _, old = self._past.popleft()
            del self._sorted[bisect_left(self._sorted, old)]
        self.label = tercile(self.bps, self._sorted) if len(self._past) >= self._warm else None
        self._past.append((ts_ns, self.bps))
        insort(self._sorted, self.bps)
        return self.label


def session_of(ts_ns: int) -> str:
    """The session a UTC epoch time falls in."""
    hour = ts_ns // 3_600_000_000_000 % 24
    return next(name for name, start in reversed(SESSION_STARTS) if hour >= start)


def clocked_feed(instrument_id: object) -> str | None:
    """The feed name of an FX pair or a metal (`frxXAUUSD` -> `xauusd`), else None: a
    synthetic, an index or a crypto has no session and no calendar here."""
    symbol = str(instrument_id).rsplit(".", 1)[0].removeprefix("frx")
    name = "".join(ch for ch in symbol.lower() if ch.isalpha())
    if is_fx(name) or (len(name) == 6 and name[:3] in METALS and name[3:] in CURRENCIES):
        return name
    return None


class Spreads:
    """One instrument's own quoted spreads over a trailing window, and their median."""

    def __init__(self, window: timedelta = WINDOW, sample: timedelta = SAMPLE) -> None:
        self._window_ns = int(window.total_seconds() * 1e9)
        self._sample_ns = int(sample.total_seconds() * 1e9)
        self._past: deque[tuple[int, float]] = deque()
        self._sorted: list[float] = []

    def update(self, bid: float, ask: float, ts_ns: int) -> None:
        # A quote with no book (Deriv sends bid == ask) is no spread, not a free one.
        if ask <= bid or (self._past and ts_ns - self._past[-1][0] < self._sample_ns):
            return
        while self._past and self._past[0][0] < ts_ns - self._window_ns:
            _, old = self._past.popleft()
            del self._sorted[bisect_left(self._sorted, old)]
        self._past.append((ts_ns, ask - bid))
        insort(self._sorted, ask - bid)

    @property
    def median(self) -> float | None:
        if len(self._sorted) < WARM_QUOTES:
            return None
        n = len(self._sorted)
        return 0.5 * (self._sorted[(n - 1) // 2] + self._sorted[n // 2])


def _quote(cache: Any, instrument_id: object) -> tuple[float, float] | None:
    """`(spread, mid)` of the newest quote, the spread 0.0 with no book; None with no quote."""
    try:
        tick = cache.quote_tick(instrument_id)
    except Exception:  # an id the cache cannot key is a feed with no quotes
        return None
    if tick is None:
        return None
    bid, ask = float(tick.bid_price), float(tick.ask_price)
    return (ask - bid, 0.5 * (bid + ask)) if ask >= bid > 0.0 else None


def decision(
    cache: Any, instrument_id: object, *, at_ns: int | None, stop: float | None
) -> dict[str, Any]:
    """Session, cost and calendar at the decision; a key is None where the state is absent.

    `cost_share` is a full spread plus the commission rate times the mid, over the mid-to-
    `stop` distance: cost in R. A rate is fixed per instrument, so no `cost` label is read
    from it - Deriv, with no book, has a `cost_share` and never a `cost`.
    """
    feed = clocked_feed(instrument_id)
    quote = _quote(cache, instrument_id)
    typical = read(cache, instrument_id).get("spread")
    out: dict[str, Any] = {"session": None, "cost": None, "cost_share": None, "calendar": None}
    if feed is not None and at_ns is not None:
        out["session"] = session_of(at_ns)
        raw = cache.get(CALENDAR_KEY)
        releases = Releases(events=[(float(t), str(c)) for t, c in json.loads(raw)] if raw else [])
        if raw and releases.codes(feed):
            near = releases.expect(feed, at_ns / 1e9) is not None
            out["calendar"] = "near" if near else "clear"
    if quote is not None:
        spread, mid = quote
        rate = commission.rate(cache, instrument_id)
        if typical and spread > 0.0:
            out["cost"] = "wide" if spread >= WIDE * typical else "normal"
        if (spread > 0.0 or rate is not None) and stop is not None and abs(mid - stop) > 0.0:
            out["cost_share"] = (spread + (rate or 0.0) * mid) / abs(mid - stop)
    return out


def _named(setting: str, choices: tuple[str, ...], environ: Mapping[str, str] | None):
    raw = (os.environ if environ is None else environ).get(setting, "")
    names = {name.strip().lower() for name in raw.split(",") if name.strip()}
    if not names:
        return None
    if unknown := names - set(choices):
        raise ValueError(f"{setting} names {sorted(unknown)}; the choices are {', '.join(choices)}")
    return frozenset(names)


def states_for(rule: str, environ: Mapping[str, str] | None = None) -> frozenset[str] | None:
    """The volatility states `rule` trades in, or None for all. A misspelt one raises."""
    return _named(f"TRADING_VOL_STATES_FOR_{rule.upper()}", STATES, environ)


def trends_for(rule: str, environ: Mapping[str, str] | None = None) -> frozenset[str] | None:
    """The trends, relative to the order's side, `rule` trades in, or None for all."""
    return _named(f"TRADING_TREND_FOR_{rule.upper()}", TRENDS, environ)


def regimes_for(rule: str, environ: Mapping[str, str] | None = None) -> frozenset[str] | None:
    """The variance-ratio regimes `rule` trades in, or None for all."""
    return _named(f"TRADING_REGIME_FOR_{rule.upper()}", REGIMES, environ)


def sessions_for(rule: str, environ: Mapping[str, str] | None = None) -> frozenset[str] | None:
    """The sessions `rule` trades in, or None for all."""
    return _named(f"TRADING_SESSIONS_FOR_{rule.upper()}", SESSIONS, environ)


def costs_for(rule: str, environ: Mapping[str, str] | None = None) -> frozenset[str] | None:
    """The cost states `rule` trades in, or None for all."""
    return _named(f"TRADING_COST_FOR_{rule.upper()}", COSTS, environ)


def calendars_for(rule: str, environ: Mapping[str, str] | None = None) -> frozenset[str] | None:
    """The calendar states `rule` trades in, or None for all."""
    return _named(f"TRADING_CALENDAR_FOR_{rule.upper()}", CALENDARS, environ)


def max_cost_share_for(rule: str, environ: Mapping[str, str] | None = None) -> float | None:
    """The largest round trip over stop distance `rule` pays, or None for no cap."""
    setting = f"TRADING_MAX_COST_SHARE_FOR_{rule.upper()}"
    raw = (os.environ if environ is None else environ).get(setting, "").strip()
    if not raw:
        return None
    if not 0.0 < (cap := float(raw)) <= 1.0:
        raise ValueError(f"{setting}={raw}: a share of the stop is in (0, 1]")
    return cap


SELECTORS = (states_for, trends_for, regimes_for, sessions_for, costs_for, calendars_for)


def selects(rule: str) -> bool:
    """Whether `rule` names any state, so that some state has to be built."""
    return any(read(rule) for read in SELECTORS) or max_cost_share_for(rule) is not None


def read(cache: Any, instrument_id: object) -> dict[str, Any]:
    """The instrument's cache entry, or {} before its first bar."""
    raw = cache.get(key(instrument_id))
    return json.loads(raw) if raw else {}


def relative(trend: int | None, side: int) -> str | None:
    """`with`, `against` or `none` for an order on `side`; None when no trend is known."""
    if trend is None:
        return None
    return "none" if trend == 0 else "with" if trend * side > 0 else "against"


def declined(
    cache: Any,
    instrument_id: object,
    side: int,
    rule: str,
    *,
    at_ns: int | None = None,
    stop: float | None = None,
) -> str | None:
    """Why an entry is outside the states `rule` trades in, or None to admit it.

    A rule naming no states is never refused; one that does is refused until the
    instrument has that label, and wherever the state is absent (no quotes, no session).
    """
    if not selects(rule):
        return None
    entry = read(cache, instrument_id)
    now = decision(cache, instrument_id, at_ns=at_ns, stop=stop)
    for what, wanted, label, order in (
        ("volatility state", states_for(rule), entry.get("state"), STATES),
        ("trend", trends_for(rule), relative(entry.get("trend"), side), TRENDS),
        ("regime", regimes_for(rule), entry.get("regime"), REGIMES),
        ("session", sessions_for(rule), now["session"], SESSIONS),
        ("cost", costs_for(rule), now["cost"], COSTS),
        ("calendar", calendars_for(rule), now["calendar"], CALENDARS),
    ):
        if wanted is not None and label not in wanted:
            asked = ",".join(name for name in order if name in wanted)
            return f"{what} is {label or 'not known yet'}, the rule trades {asked}"
    cap, share = max_cost_share_for(rule), now["cost_share"]
    if cap is not None and (share is None or share > cap):
        read_as = "not known" if share is None else f"{share:.1%}"
        return f"round trip over stop is {read_as}, the rule pays at most {cap:.1%}"
    return None


class VolStateConfig(ActorConfig, frozen=True):
    """One bar type per instrument: two on one instrument would write one key twice."""

    bar_types: tuple[str, ...] = ()
    half_life_s: float = HALF_LIFE.total_seconds()
    window_s: float = WINDOW.total_seconds()
    warm_s: float = WARM.total_seconds()
    #: Request the trailing window on start, so a deploy is labelled at once.
    request_history: bool = True
    #: Subscribe each instrument's quotes for its typical spread; only a cost reader sets it.
    quotes: bool = False
    #: Hold the calendar `ReleaseWatch` publishes; only a calendar reader sets it.
    calendar: bool = False


class VolatilityState(Actor):
    """Labels each instrument on every closed bar; writes the cache, publishes changes."""

    def __init__(self, config: VolStateConfig) -> None:
        super().__init__(config)
        self._cfg = config
        self._states: dict[str, State] = {}
        self._spans: dict[str, float] = {}
        self._spreads: dict[str, Spreads] = {}
        self._releases = Releases()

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
            if self._cfg.quotes:
                self._spreads[str(bar_type.instrument_id)] = Spreads(
                    timedelta(seconds=self._cfg.window_s)
                )
                self.subscribe_quote_ticks(bar_type.instrument_id)
            if self._cfg.request_history:
                try:
                    start = self.clock.utc_now() - timedelta(seconds=self._cfg.window_s)
                    self.request_bars(bar_type, start=start)
                except Exception as exc:  # pragma: no cover - the transport's shapes
                    self.log.warning(f"could not request history for {raw}: {exc}")
        if self._cfg.calendar:
            topics.subscribe(self, topics.EVENTS, self.on_releases)
        self.log.info(f"volatility state on {len(self._states)} instrument(s)")

    def on_quote_tick(self, tick: Any) -> None:
        spreads = self._spreads.get(str(tick.instrument_id))
        if spreads is not None:
            spreads.update(float(tick.bid_price), float(tick.ask_price), tick.ts_event)

    def on_releases(self, payload: Any) -> None:
        self._releases.note(rows_of(payload))
        self.cache.add(CALENDAR_KEY, json.dumps(self._releases.events).encode())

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
        spreads = self._spreads.get(str(instrument))
        self.cache.add(
            key(instrument),
            json.dumps(
                {
                    "state": label,
                    "bps": state.bps,
                    "trend": state.trend,
                    "regime": state.regime,
                    "spread": None if spreads is None else spreads.median,
                    "bar_type": name,
                    "ts": state.ts,
                }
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
    "CALENDARS",
    "CALENDAR_KEY",
    "COSTS",
    "HALF_LIFE",
    "KEY",
    "REGIMES",
    "SELECTORS",
    "SESSIONS",
    "SESSION_STARTS",
    "STATES",
    "TRENDS",
    "WARM",
    "WIDE",
    "WINDOW",
    "Spreads",
    "State",
    "VolStateConfig",
    "VolatilityState",
    "calendars_for",
    "clocked_feed",
    "costs_for",
    "decision",
    "declined",
    "key",
    "max_cost_share_for",
    "read",
    "regimes_for",
    "relative",
    "selects",
    "session_of",
    "sessions_for",
    "states_for",
    "tercile",
    "trends_for",
]
