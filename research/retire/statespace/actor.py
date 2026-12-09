"""`statespace` as a Nautilus Actor.

The whole adapter surface is `on_bar`: a Nautilus `Bar` becomes the payload
`Engine.observe_bar` already takes, and the reading it returns is published on
the message bus. Nothing in the package changed to make this work, which was
the question the spike asked.

**Measured against the old path rather than assumed equal.** Identical bars out
of `prices.db`, all eleven fields of every `Readout`, empty state on both
sides:

| feed | interval | result |
| --- | --- | --- |
| eurusd | 1m, 5m | identical, bit for bit |
| spx500 | 15m | identical, 2,941 readouts |
| gold | 5m | worst relative 9.4e-12 - float noise |
| btc | 15m | worst relative 5.7e-14 |
| btc | 1m | worst relative 3.2e-05 |

`research/baseline/` holds the implementation those numbers came from.

**Two conversions carry all the risk**, and both were found by getting them
wrong first:

`ts_event` on a Nautilus bar is the bar's **close**, and `observe_bar` wants
the bar's **open** - `prices` writes the open and `prices.db` stores it. The
subtraction below is that conversion. It is not a cosmetic difference:
`observe_bar` refuses a bar whose time is not strictly after the last one, so
feeding it closes where it expects opens does not shift the series by one bar,
it silences the series after the first.

`Price` and `Quantity` are fixed-precision, so the instrument's declared
precision truncates the input before the fold sees it. btc at its tradable two
decimals moves a 1m reading by 3e-5 relative while 15m stays at float noise,
because truncation matters in proportion to how small a bar's range is against
its tick size. And a volume precision of 0 rounded 701 of 3,000 btc volumes to
zero - they run 0.28, 0.45, 0.48 - which flipped `paced`, since `facade`
decides it as `paced and volume > 0`. That looked exactly like a knife-edge
threshold inside statespace and was the conversion throwing the volume away.
"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

from nautilus_trader.common.actor import Actor
from nautilus_trader.common.config import ActorConfig
from nautilus_trader.model.data import Bar, BarType

from till_infinity.utils import topics

from .composition import cohort
from .observables import noticing

#: How long a bar's aggregation unit lasts, in seconds.
#:
#: **Parsed from the `BarType`, not looked up per venue.** This used to import
#: the MT5 adapter's table, which made the Actor MT5-specific for the sake of
#: a constant - and `LAYERS` is right to forbid it: an actor that knows a venue
#: cannot be run against another one, or against a backtest catalogue. A bar
#: spec carries its own step and unit, so nothing here needs a venue.
UNIT_SECONDS: dict[str, float] = {
    "SECOND": 1.0,
    "MINUTE": 60.0,
    "HOUR": 3600.0,
    "DAY": 86_400.0,
    "WEEK": 604_800.0,
}

#: Nautilus aggregation -> the interval name `statespace` keys its state on.
#: Its settings default to `("1m", "5m")`, and those are also the only
#: intervals with no malformed bars in the store: close outside `[low, high]`
#: appears on about 1,200 daily and weekly bars and on none intraday.
INTERVALS: dict[str, str] = {
    "1-MINUTE": "1m",
    "5-MINUTE": "5m",
    "15-MINUTE": "15m",
    "30-MINUTE": "30m",
    "1-HOUR": "1h",
    "4-HOUR": "4h",
    "1-DAY": "1d",
}

#: How often the fold says where its bars went, in seconds. Five minutes: it is
#: a reading for a person reading a log after the fact, not a monitor.
TALLY_EVERY = 300.0


def _saturation_detail(report: dict) -> str:
    """Which end the pinned members are at, and what their excess reads.

    **A count cannot choose a remedy**, and this warning was a count. A member
    at the ceiling wanted more process noise than its clamp allows - the case
    `adapting-strata.md` measured at `R = 0.265`, where the loop's own excess
    read 2.413 against a sample of 2.227. A member at the floor wanted less,
    which is where the constant-sigma family goes. Opposite defects, opposite
    fixes, and the service said only how many.

    Empty when there is nothing to add, so the sentence reads the same as it
    did whenever the detail is unavailable.
    """
    if not report:
        return ""
    ends: dict[str, list[float]] = {}
    named: list[str] = []
    for key, rows in sorted(report.items()):
        feed, interval = key if isinstance(key, tuple) else (str(key), "")
        for name, end, _factor, excess in rows:
            ends.setdefault(end, []).append(excess)
            named.append(f"{feed}/{interval} {name}" if interval else f"{feed} {name}")
    if not ends:
        return ""
    parts: list[str] = []
    for end in sorted(ends):
        values = [v for v in ends[end] if math.isfinite(v)]
        if values:
            parts.append(
                f"{len(ends[end])} at the {end} (excess {min(values):.2f}-{max(values):.2f})"
            )
        else:
            parts.append(f"{len(ends[end])} at the {end} (excess unknown)")
    #: Capped, because this is one line in a periodic report and a desk with
    #: every member pinned would otherwise bury the rest of it.
    shown = named[:6]
    more = f" +{len(named) - len(shown)} more" if len(named) > len(shown) else ""
    return f" - {', '.join(parts)}; {', '.join(shown)}{more}"


class StatespaceConfig(ActorConfig, frozen=True):
    """What to fold, and where to publish it."""

    bar_types: tuple[str, ...] = ()
    #: The bus topic for a reading. Taken from `proposing.TOPIC` so a
    #: subscriber written against the old bus keeps working.
    topic: str = "statespace.dispersion"
    #: Map a Nautilus symbol to the feed name `statespace` keys state on, where
    #: they differ. An unmapped symbol is lowercased.
    feeds: dict[str, str] | None = None
    #: Detectors from `till_infinity.indicators` to register against every bar
    #: type, as `name` or `name:source` - the keys of
    #: `indicators.BAR_DETECTORS` and the `Reading` each one reads.
    #:
    #: Empty by default. An indicator that nothing reads still costs a fold per
    #: bar, and this actor's job is the dispersion reading; the detectors are
    #: here because a *discovery* run wants to sweep them over the same stream
    #: the model sees, not because the fold needs them.
    indicators: tuple[str, ...] = ()
    #: The topic trading proposals go on. **A second topic rather than a field
    #: on the reading**, for the reason `proposing.TOPIC` gives: two producers
    #: on a topic named after one of them is how a consumer loses track of
    #: which produced what, and a separate topic is one subscription to remove.
    proposals_topic: str = "statespace.proposals"
    #: Whether to publish them. Default on, matching
    #: `config.Settings.proposals`, and the same argument applies: the standing
    #: reason not to ship a producer switched off is `trading.turn_exit`, which
    #: "has never once run in production" while its end-to-end path passed
    #: every test.
    proposals: bool = True
    #: The transition topic. **Separate from `topic` because of the
    #: arithmetic**: 207 armed feed-intervals at 1m is twelve thousand
    #: readings an hour, which is useless to a consumer deciding what to look
    #: at. A notice fires on a change of state and then stays quiet for
    #: `signal_quiet_hours`.
    signals_topic: str = "statespace.signals"
    #: Whether to load the saved fold progress on start. **Live must; a
    #: backtest must not.**
    #:
    #: `Engine.observe_bar` refuses a bar at or before the last timestamp
    #: folded for that feed-interval, which is right for a live service being
    #: re-announced a backfill and fatal for a backtest: the first run over a
    #: window saves `seen.at` at the window's end, so every later run over the
    #: same window is rejected bar for bar. Measured on a 5,135-bar cell - run
    #: one placed 18 orders, run two placed 0, same process and same data - and
    #: in a 72-cell sweep the first cell poisons the other seventy-one.
    restore: bool = True
    #: How many historical bars to request per feed on start, to warm the
    #: members that `restore` does **not** restore.
    #:
    #: `Engine.restore()` reads a progress file and says the members warm by
    #: replay; nothing replayed, because this actor only subscribed. So every
    #: restart left each feed waiting `warm_bars` live bars - fifteen hours at
    #: 15m and 60 bars - with the engine's warmup gate reading a count from a
    #: file while the model it gates was empty.
    #:
    #: Larger than `warm_bars` on purpose: a request is answered best-effort
    #: and some of what comes back is older than the last bar folded, which
    #: warms the member and is deliberately silent. 0 disables the request,
    #: which is what a backtest wants - the replay is its own data.
    warm_bars_request: int = 250
    #: Where the fold state lives, overriding `STATESPACE_STATE_DIR`. A
    #: backtest points this at a directory of its own so a measurement can
    #: neither read the live desk's progress nor leave any behind.
    state_dir: str | None = None
    #: Intervals to fold, overriding `STATESPACE_INTERVALS`. **`None` means
    #: "whatever `bar_types` subscribes to", which is the only value that
    #: cannot be silently wrong.**
    #:
    #: `config.DEFAULT_INTERVALS` is `('1m', '5m')` while every catalogue bar
    #: is 15-minute, so `Settings.wants` returned `False` for all 5,135 bars of
    #: a run and `observe_bar` returned `None` for each. That return also
    #: covers "unwarmed" and "no variance", so there was nothing to see: no
    #: log, no exception, and nine of twelve sweep leaves reporting `+0.00 over
    #: 0 positions` as though the rules had declined to trade.
    #:
    #: Deriving it from the subscription removes the mismatch by construction
    #: and costs nothing: folding the interval the actor is handed is strictly
    #: cheaper than folding an interval nobody sends. The cost argument behind
    #: `DEFAULT_INTERVALS` is about the *product* of feeds and intervals, which
    #: this does not widen.
    intervals: tuple[str, ...] | None = None


def alert_for(proposal: dict[str, Any]) -> dict[str, Any] | None:
    """One proposal as a notification payload, or `None` if it is not one.

    **`shape` goes inside `fields`.** `proposal_for` stamps a top-level
    `shape` and its comment says it is "routed on by
    `notifications/filters.py`" - it is not. `filters.Filter.key` reads
    `fields.get("shape") or source`, so a top-level one is invisible and the
    alert is dropped as `shape '' not in [...]` with nothing logged at the
    publisher. The same comment records that happening once already.

    A free function because `msgbus` and `log` are read-only on the Cython
    `Actor`, so a test cannot replace them - the payload is the thing worth
    asserting and this is the shape of it.
    """
    if not isinstance(proposal, dict):
        return None
    features = proposal.get("features") or {}
    side = int(proposal.get("direction") or 0)
    feed = str(proposal.get("feed") or "")
    if not feed or side == 0:
        return None
    named = "long" if side > 0 else "short"
    return topics.alert(
        shape="statespace",
        title=f"{feed} {named} proposal",
        body=str(proposal.get("detail") or ""),
        source="statespace",
        instrument=feed,
        event="proposal",
        feed=feed,
        interval=str(proposal.get("interval") or ""),
        side=named,
        surprise=features.get("surprise"),
        vol_bps=features.get("vol_bps"),
        probability=features.get("probability"),
    )


class StatespaceActor(Actor):
    """Folds bars into a dispersion reading and publishes it.

    Also the place indicators get registered, when asked for. **`Actor` carries
    the whole indicator API** - `register_indicator_for_bars`,
    `register_indicator_for_quote_ticks`, `register_indicator_for_trade_ticks`,
    `registered_indicators` and `indicators_initialized` - identically to
    `Strategy`, which adds nothing to it. So an actor can hold detectors
    without pretending to be a strategy, and the engine feeds them: no handler
    here calls `handle_bar`, and `on_bar` runs *after* Nautilus has updated
    every registered indicator for that bar.

    That is what makes this the right home for a discovery sweep. The sweep
    reads the same bars the model folded, through detectors the engine warmed,
    with no second copy of the stream to drift from the first.
    """

    def __init__(self, config: StatespaceConfig) -> None:
        super().__init__(config)
        self._cfg = config
        self._engine: Any = None
        self._seconds: dict[str, float] = {}
        #: Proposals published, counted here because the engine cannot see them.
        self._proposals = 0
        #: Transition state: the width each feed-interval is judged against,
        #: and when each kind was last said. Held here rather than in the
        #: engine because it is about what has been *announced*, which is a
        #: property of this publisher and not of the fold.
        self._notices = noticing.Notices()
        #: Cross-instrument pooling. **Unoriented**, because the subject is a
        #: log-variance rate and volatility carries no sign: `cohort.py` says
        #: why, and `regime-granularity.md` measured that this is the half of
        #: the finding that pools - volatility agrees across cohorts at z
        #: +22.4 and direction does not agree across them at all.
        self._pool = cohort.Pool()
        #: Historical bars folded on start, reported in the tally so a feed
        #: that warmed from replay can be told from one that waited.
        self._warmed = 0
        #: `(bar type, detector name, source)` -> the indicator, so a reader
        #: can find one without matching on `registered_indicators` order.
        self.detectors: dict[tuple[str, str, str], Any] = {}

    def on_start(self) -> None:
        # Imported here, not at module scope: `statespace` is a separate
        # distribution, and `stack.py` has the same import inside its runner
        # for the same reason - a deleted directory should fail one supervised
        # task rather than the whole node.
        from . import config as ss_config
        from .engine import Engine

        settings = ss_config.Settings.from_env()
        if self._cfg.state_dir is not None:
            settings = replace(settings, state_dir=Path(self._cfg.state_dir))
        folds = self._cfg.intervals or self._subscribed_intervals()
        if folds:
            settings = replace(settings, intervals=tuple(folds))
        self._engine = Engine(settings=settings)
        if self._cfg.restore:
            self._engine.restore()

        for raw in self._cfg.bar_types:
            bar_type = BarType.from_str(raw)
            self._seconds[str(bar_type)] = _seconds(bar_type)
            self._register(bar_type)
            self.subscribe_bars(bar_type)
            # **Ask for history, because the members start empty.**
            #
            # `Engine.restore()` reads a progress file and says in its own
            # docstring that the members are not restored - they "warm by
            # replay". Nothing replayed: this actor only ever subscribed, so
            # after every restart each feed waited `warm_bars` *live* bars
            # before it could say anything, which at 15m and 60 bars is
            # fifteen hours. Requesting the history makes the replay the
            # restore has always assumed.
            if self._cfg.warm_bars_request:
                # `start` is positional and required: a request with no window
                # is a `TypeError`, not a request for everything. It is asked
                # for as a span of this bar type rather than a date, so the
                # same number of bars is covered whatever the interval.
                span = self._seconds[str(bar_type)] * self._cfg.warm_bars_request
                self.request_bars(
                    bar_type,
                    self.clock.utc_now() - timedelta(seconds=span),
                    limit=self._cfg.warm_bars_request,
                )
            self.log.info(f"folding {bar_type}")

        # **Say where the bars went, periodically.** `observe_bar` returns
        # `None` for six reasons and `_propose` for its own, so a desk that
        # trades nothing could be any of eight things - and on 2026-11-04,
        # with 693 bars published and no decision recorded for seven days,
        # none of them was counted. This reports and never acts: every one of
        # those reasons is a legitimate state, and a quiet fold is what a
        # warming feed looks like.
        self.clock.set_timer(
            name="statespace-tally",
            interval=timedelta(seconds=TALLY_EVERY),
            callback=lambda _event: self._say_tally(),
        )

    def _say_tally(self) -> None:
        """One line: bars in, readouts out, proposals out, and what ate them."""
        if self._engine is None:
            return
        tally = dict(self._engine.tally)
        if not tally.get("bars"):
            self.log.warning(
                "statespace: no bar has reached the fold at all - the actor is "
                "subscribed and `on_bar` is not being called"
            )
            return
        reading = " ".join(f"{name}={value}" for name, value in sorted(tally.items()))
        line = (
            f"statespace: {reading} proposals={self._proposals} "
            f"notices={self._notices.sent} warmed={self._warmed}"
        )
        saturated = getattr(self._engine, "saturated", 0)
        if saturated:
            # **The condition that was silent.** A matching loop against its
            # clamp keeps returning numbers, so every member can run out of
            # process noise without one line looking out of the ordinary.
            # `adapting-strata.md` found it by looking and measured a spread
            # three times too small at `R = 0.265`; the shipped `R = 0.670`
            # does not reach the clamp, so this is expected to stay absent -
            # which is the point of having it.
            line += (
                f" - {saturated} feed-interval(s) with a member on its lever's "
                f"stop, so their spread cannot be trusted"
                f"{_saturation_detail(getattr(self._engine, 'saturation', {}))}"
                f": see adapting-strata.md"
            )
        if tally.get("readouts"):
            self.log.info(line)
        else:
            # Every bar was swallowed. Which reason it was is the whole
            # diagnostic, and it is in the counters above.
            self.log.warning(f"{line} - no bar has produced a readout")

    def _subscribed_intervals(self) -> tuple[str, ...]:
        """The intervals `bar_types` names, deduplicated and in order.

        An empty `bar_types` returns empty, which leaves `Settings` as the
        environment configured it - the live node's case when `STATESPACE_BARS`
        is unset and no actor is built at all.
        """
        found: list[str] = []
        for raw in self._cfg.bar_types:
            name = _interval(BarType.from_str(raw))
            if name and name not in found:
                found.append(name)
        return tuple(found)

    def _register(self, bar_type: BarType) -> None:
        """Build the configured detectors and hand them to Nautilus.

        Registration happens **before** `subscribe_bars`, so an indicator
        cannot miss the first bar of the subscription. The two orders are
        indistinguishable on a live feed, which arrives milliseconds later, and
        differ on a backtest, which delivers the first bar immediately.

        An unknown name raises here rather than being skipped. A detector the
        config asked for and the actor quietly did not build is a sweep that
        reports a null for a question it never asked.
        """
        from till_infinity.indicators import BAR_DETECTORS, build_detector

        for entry in self._cfg.indicators:
            name, _, wanted = entry.partition(":")
            if name not in BAR_DETECTORS:
                raise ValueError(
                    f"{entry!r} is not a known detector. "
                    f"`indicators.BAR_DETECTORS` has {sorted(BAR_DETECTORS)}."
                )
            # `build_detector` picks the unit that matches the source's
            # dimension, so a config naming a source cannot produce a
            # miscalibrated detector.
            indicator = build_detector(name, wanted or None)
            source = indicator.source
            self.register_indicator_for_bars(bar_type, indicator)
            self.detectors[str(bar_type), name, str(source)] = indicator
            self.log.info(f"registered {name} on {source} for {bar_type}")

    def on_stop(self) -> None:
        """Cancellation saves.

        A service stopped cleanly that comes back having forgotten the last
        five minutes is a service whose counters cannot be trusted to say
        whether it was running.
        """
        if self._engine is not None:
            self._engine.save(force=True)

    def on_historical_data(self, data: Any) -> None:
        """Fold requested history, which warms and never speaks.

        Nautilus delivers a `request_bars` response here rather than to
        `on_bar`, so a model that warms by replay needs this handler to exist
        at all. The engine refuses to publish anything for a bar at or before
        the last one it folded, so these warm the member and produce no
        readout and no proposal - a decision taken on a bar hours old would
        name a price that has gone.
        """
        if self._engine is None:
            return
        rows = data if isinstance(data, (list, tuple)) else [data]
        folded = 0
        for row in rows:
            if not isinstance(row, Bar):
                continue
            self._engine.observe_bar(self._payload(row))
            folded += 1
        if folded:
            self._warmed += folded
            self._engine.save()

    def on_bar(self, bar: Bar) -> None:
        if self._engine is None:
            return
        payload = self._payload(bar)
        readout = self._engine.observe_bar(payload)
        if readout is None:
            return  # out of scope, unwarmed, or no variance - all expected
        self._engine.save()
        reading = payload_for(readout)
        settings = self._engine.settings
        if getattr(settings, "cohorts", False):
            # Nested under one key rather than merged flat: a feed can belong
            # to two cohorts - USDJPY carries both USD and JPY - so a flat
            # merge would pick one and drop the other in silence.
            reading.update(cohort.fields_for(self._pool, readout))
        topics.publish(self, self._cfg.topic, reading)
        self._notice(readout, reading, settings)
        proposal = self._propose(readout, payload)
        if proposal is not None:
            self._proposals += 1
            topics.publish(self, self._cfg.proposals_topic, proposal)
            self._announce(proposal)

    def _notice(self, readout: Any, reading: dict[str, Any], settings: Any) -> None:
        """Publish a transition on `signals_topic`, if this bar is one.

        **Four settings had no reader.** `STATESPACE_SIGNALS`,
        `STATESPACE_SIGNAL_SURPRISE`, `STATESPACE_SIGNAL_WIDTH` and
        `STATESPACE_SIGNAL_QUIET_HOURS` stayed live in `config.Settings` while
        the mechanism that read them retired with `service.Watcher`, so an
        operator could set any of the four to no effect at all.

        Never raises: this runs inside `on_bar`, for the reason `_announce`
        gives - an exception here would stop the fold over a message.
        """
        if not getattr(settings, "signals", False):
            return
        try:
            change = self._notices.of(readout, settings)
            if change is None or self._notices.quiet(readout, change[0], settings, at=readout.at):
                return
            topics.publish(
                self,
                self._cfg.signals_topic,
                noticing.notice_for(reading, readout, *change),
            )
            self._notices.sent += 1
        except Exception as exc:  # pragma: no cover - defensive
            self.log.warning(f"could not publish the transition: {exc}")

    def _announce(self, proposal: dict[str, Any]) -> None:
        """Publish the proposal to `alerts`, where the notifier can see it.

        The payload is built by `alert_for`, a free function, because `msgbus`
        and `log` are read-only on the Cython `Actor` and cannot be replaced in
        a test - the same reason `feed_reading` in the MT5 data client is a
        pure function asserted directly rather than through its log call.

        **A proposal is the desk's decision, and nothing told anyone.**
        `proposal_for` already stamps `shape: "statespace"` and its comment
        records that `NOTIFY_SHAPES` once "silently dropped every statespace
        alert while the path itself worked" - but it is published to
        `statespace.proposals`, which the notifier does not subscribe to, and
        the notifier's filter reads `fields.shape` rather than a top-level
        one. Two near-misses in the same direction, so the fix is to publish
        on `alerts` in the shape the filter actually reads.

        Never raises: this runs inside `on_bar`, and an exception here would
        stop the fold over a message.
        """
        try:
            payload = alert_for(proposal)
            if payload is not None:
                topics.publish(self, topics.ALERTS, payload)
        except Exception as exc:  # pragma: no cover - defensive
            self.log.warning(f"could not announce the proposal: {exc}")

    def _propose(self, readout: Any, payload: dict[str, Any]) -> dict[str, Any] | None:
        """The trading proposal this bar is, or `None`. **Does not publish.**

        **This was the gap in the Nautilus port.** `service.py` published on
        `PROPOSES` and the actor did not, so `config.Settings.proposals` was on
        and nothing came out of the actor path - a producer whose own tally
        counts what it sent, which is the bug that hid `statespace.proposals`
        for weeks.

        **The bar carries the sign, not the readout.** This service folds log
        variance, so a side taken from the reading would be the side of a
        *volatility* move published as a price claim - the category error
        already corrected twice in this package. `proposing.direction_of`
        takes it from the triggering bar's own body, which is continuation.

        Returning the payload rather than sending it keeps the decision
        testable: `Actor.msgbus` is a read-only Cython attribute, so an actor
        built without its engine cannot be handed a bus, and a method that
        both decides and publishes can only be tested with one.
        """
        if not self._cfg.proposals:
            return None
        from . import proposing

        return proposing.proposal_for(readout, payload)

    def _payload(self, bar: Bar) -> dict[str, Any]:
        bar_type = str(bar.bar_type)
        symbol = bar.bar_type.instrument_id.symbol.value
        feeds = self._cfg.feeds or {}
        # **The slash has to go, and its absence here cost every trade.**
        # `strategies/sizes.feed_of` keys a feed as `symbol.lower()` with the
        # slash stripped, and `Surprise.wants` checks the published feed
        # against `SurpriseProfile.feeds`, which holds `eurusd`. This side
        # kept the slash, so a catalogue instrument named `EUR/USD` published
        # `eur/usd`, matched nothing, and **every proposal was declined on
        # every slashed instrument** - a backtest over 10,270 bars and quotes
        # that placed not one order and raised nothing.
        #
        # Stripped here rather than widened there: a feed name is one thing,
        # and `exposure.LEGS` and the statespace store are both already keyed
        # without the separator. `feeds` still overrides, for a venue whose
        # symbol maps to a feed name no rule could guess.
        return {
            "feed": feeds.get(symbol, symbol.lower().replace("/", "")),
            "interval": _interval(bar.bar_type),
            # ts_event is the close; the fold wants the open.
            "time": (bar.ts_event / 1e9) - self._seconds.get(bar_type, 0.0),
            "open": float(bar.open),
            "high": float(bar.high),
            "low": float(bar.low),
            "close": float(bar.close),
            "volume": float(bar.volume),
            # Nautilus only delivers a bar once it has closed, so this is
            # always true here - stated rather than omitted, because
            # `observe_bar` fails *open* on a missing key and a future source
            # that does deliver forming bars would be folded silently.
            "closed": True,
        }


#: The one reading per catalogued detector that a sweep thresholds on, as the
#: attribute to take off the warmed indicator.
#:
#: **This table is here and not in `indicators/` on purpose.** A detector
#: exposes several readings - `Trendlines` alone has `spread_vol`,
#: `converging`, `broke`, `held` and `extent_vol` - and *which one is the
#: candidate* is a decision about the search, not a property of the detector.
#: Putting it in the catalogue would make `indicators` carry a search's
#: opinion; putting it here means a sweep that wants a different reading
#: passes `read=` and records that it did.
#:
#: A signed reading is taken as a **magnitude** for a dispersion question, and
#: that is recorded rather than quietly done: the statistic is a forward
#: *absolute* move, so a signed trigger would be asking a direction question
#: under a dispersion label - and direction is the one question measured closed
#: here. `searching.Candidate.question` is what distinguishes them, and a
#: caller asking the direction question should pass a signed `read`.
READINGS: dict[str, str] = {
    "changepoint": "changepoint",
    "cusum": "pressure",
    "focus": "statistic",
    "trend": "efficiency",
    "efficiency": "efficiency",
    "variance_ratio": "z",
    "slope": "change_z",
    "trendlines": "spread_vol",
    # How many swings in the window are not yet confirmed: the honest measure
    # of how much of the current shape is still provisional, and the only
    # reading on `Pips` that is not a structure label. The labels themselves
    # are swept properly by `shaping.word_reader`, which fires at a swing's
    # confirmation index rather than at its extreme.
    "pips": "provisional",
    "displacement": "size_vol",
    # Gaps **open as of this bar**, which is the causal count. `Gaps` is the
    # incremental form for exactly this reason: a gap list holding only
    # *unfilled* gaps is lookahead the moment it is read as of a time before
    # the fill was known, and that mistake read +0.50R a trade as a bias.
    "gaps": "count",
    # ── Nautilus's own, and only the ones whose reading is scale-free ──
    #
    # **The rest of `FRAMEWORK` is absent for a units reason, not an oversight.**
    # `bars.check_scale` refuses one of ours whose threshold would be in the
    # instrument's own units - a reading divided by the wrong dimension "reads
    # perfectly calibrated at a price near 1.0, where a relative spread and a
    # price distance are the same number, and is wrong by a factor of the price
    # everywhere else". It cannot refuse one of Nautilus's, because theirs take
    # no `unit_from`: `AverageTrueRange.value` is a price distance, `sma` and
    # `bollinger` are prices, `obv` and `vwap` carry volume. A sweep
    # thresholding any of those puts a gold threshold on EURUSD.
    #
    # These three are **bounded** by construction - `rsi` runs 0 to 1, `aroon`
    # and `value_k` run to 100 - so one threshold means the same thing on every
    # instrument. A caller that wants `atr` can still have it through `read=`,
    # by dividing by something, and that division is the decision the absence
    # is making visible.
    #
    # `roc` is deliberately not here although it is dimensionless. A rate of
    # change is a return, so it has no units - but its *scale* is the
    # instrument's volatility, and the 90th percentile of a 14-bar EURUSD
    # return is 0.00126 where BTC's is two orders of magnitude larger. A
    # dimensionless reading is not a scale-free one, and only the second is
    # safe to threshold across a panel.
    "rsi": "value",
    "aroon": "value",
    "stochastics": "value_k",
}


def detector_reader(
    name: str,
    source: str | None = None,
    *,
    bar_type: str = "SWEEP.SIM-1-HOUR-LAST-EXTERNAL",
    precision: int = 8,
    read: Any = None,
    signed: bool = False,
    **kwargs: Any,
) -> Any:
    """A `searching.Reader` for one catalogued detector on one source.

    **The seam between the panel and the sweep, and it lives here because this
    is the only file in `statespace` that may import `nautilus_trader`.** The
    33 detectors reachable through `indicators.build_detector` are Nautilus
    `Indicator`s, and `searching.py` must not know what a `Bar` is - so this
    turns a name into a function from candles to one float per candle, and the
    sweep holds that function as a value.

    Holding it as a value is what makes the null arms work: a **series** arm
    manufactures candles and the sweep re-runs *the same reader* over them,
    which is what "null every candidate against a walk through the same
    detector" means mechanically. Four alternating-detector readings came out
    level with a walk because the detector's own structure was in both arms,
    and that only shows up if the detector really is re-run.

    `precision=8` is deliberately **not** a tradable precision. `Price` is
    fixed-precision, so an instrument's declared precision truncates the feed
    before the detector sees it - btc at its tradable two decimals moves a 1m
    reading by 3e-5 relative, and a volume precision of 0 rounded 701 of 3,000
    btc volumes to zero. A sweep measures the series rather than a fill, so it
    takes the series undamaged and the fill cost is applied downstream.

    `read` overrides `READINGS`: a callable taking the indicator and returning
    a float, for a detector whose candidate reading is not the table's.
    """
    from nautilus_trader.model.objects import Price, Quantity

    from till_infinity.indicators import BAR_DETECTORS, FRAMEWORK, Reading, build_detector

    if read is None:
        if name not in READINGS:
            known = sorted(set(BAR_DETECTORS) | set(FRAMEWORK))
            raise ValueError(
                f"{name!r} has no catalogued sweep reading. `READINGS` covers "
                f"{sorted(READINGS)}; the detectors are {known}. Pass `read=` with the "
                f"reading this trial is about - a detector exposes several and which "
                f"one is the candidate is a decision about the search."
            )
        attribute = READINGS[name]

        def take(indicator: Any) -> float:
            return float(getattr(indicator, attribute))
    else:
        take = read

    wanted = Reading(source) if source else None
    kind = BarType.from_str(bar_type)
    volume = Quantity(1, 0)

    def reader(candles: Any) -> list[float]:
        indicator = build_detector(name, wanted, **kwargs)
        step = int(_seconds(kind) * 1_000_000_000)
        out: list[float] = []
        for i, (open_, high, low, close) in enumerate(candles):
            indicator.handle_bar(
                Bar(
                    kind,
                    Price(open_, precision),
                    Price(high, precision),
                    Price(low, precision),
                    Price(close, precision),
                    volume,
                    ts_event=(i + 1) * step,
                    ts_init=(i + 1) * step,
                )
            )
            try:
                got = take(indicator)
            except (AttributeError, TypeError, ValueError):
                out.append(float("nan"))
                continue
            out.append(float("nan") if got is None else (got if signed else abs(float(got))))
        return out

    return reader


def _interval(bar_type: BarType) -> str:
    """What this actor calls the bar's clock, as a deploy writes it.

    The seven time clocks are tabulated, because their names are not derivable
    - `1-HOUR` is `1h` and nothing in the spec says so.

    **An activity clock's name is derived instead**, so `500-TICK-MID` folds
    under `500tick`. A clock is a fold key here, and a tick clock is a
    different clock from a time clock rather than a variant of one - which is
    the point of having it: `node/desks.spec_for` is the only thing that can
    produce one, and it writes the same name back.
    """
    spec = str(bar_type.spec)
    for key, name in INTERVALS.items():
        if spec.startswith(key):
            return name
    parts = spec.split("-")
    if len(parts) >= 2 and parts[0].isdigit() and parts[1] not in UNIT_SECONDS:
        return f"{parts[0]}{parts[1].lower()}"
    raise ValueError(f"{bar_type} has no statespace interval - known: {sorted(INTERVALS.values())}")


def _seconds(bar_type: BarType) -> float:
    """The bar's length, from its own spec.

    `str(spec)` is `<step>-<unit>-<price type>`, so `4-HOUR-LAST` is four
    hours. Multiplying rather than tabulating means a step this desk has never
    used - 3-MINUTE, 2-HOUR - works without an edit.

    **An activity clock has no length and gets `0.0`, which means the fold
    reads the bar's close as its time.** A `Bar` carries only `ts_event`, the
    close, so the open of a 500-tick bar is not recoverable from it - there is
    no duration to subtract. Zero is the honest answer rather than a wrong one,
    and the consequence has to be stated because it is the kind of thing that
    invents structure: a tick clock's timestamps sit up to one bar later than a
    time clock's, so **a cross-clock comparison has to align on the close**.
    `the-q-clock-is-an-activity-clock` already requires matching spans and bar
    counts across clocks; this adds matching the edge they are stamped at.
    """
    parts = str(bar_type.spec).split("-")
    if len(parts) < 2 or not parts[0].isdigit():
        raise ValueError(
            f"{bar_type} has no length this actor can read - units: {sorted(UNIT_SECONDS)}"
        )
    if parts[1] not in UNIT_SECONDS:
        return 0.0
    return int(parts[0]) * UNIT_SECONDS[parts[1]]


def payload_for(readout: Any) -> dict[str, Any]:
    """A `Readout` as the payload the `statespace.dispersion` contract declares.

    **The keys are the consumer's, and this had two of them wrong.** The one
    reader of this topic is `strategies/context.Context.observe_width`, which
    takes `log_variance` and `time` and returns early on either being absent -
    so the ported actor published `value` and `at` and every payload it ever
    sent would have been dropped at the first `isinstance` check, silently,
    had anything been subscribed. It carried no `surprise`, no `band` and
    neither `spread_rule` nor `spread_saturated` either, which are the three
    things a recorded width is worth having: `Width.banded` is false without a
    band, and `spread` and `surprise` are **not comparable** across a rule
    change or a saturated loop, so a join over cards spanning one is a join
    over two different quantities.

    `walls`, `quantiles` and `absorbs` are this actor's own additions and stay
    - they are computed either way, and they are the only reading of where the
    discrete chain thinks the edges are.

    JSON-safe throughout, because it goes on a bus and a `Price` or an `Enum`
    survives an in-process publish and not a serialised one.
    """
    out: dict[str, Any] = {
        "feed": readout.feed,
        "interval": readout.interval,
        "time": float(readout.at),
        # Log variance, which is the space the members were fitted in. A reader
        # wanting a standard deviation per bar takes `exp(log_variance / 2)`.
        "log_variance": float(readout.value),
        "spread": float(readout.spread),
        "surprise": float(readout.surprise),
        "family": readout.family,
        "absorbs": readout.absorbs,
        "paced": bool(readout.paced),
        "pace_factor": float(readout.pace_factor),
        "seen": int(readout.seen),
        "spread_rule": str(readout.spread_rule),
        "spread_saturated": bool(readout.spread_saturated),
        "walls": [float(w) for w in readout.walls],
        "quantiles": [[float(q), float(v)] for q, v in readout.quantiles],
    }
    if readout.fair_variance:
        # **A fair *volatility*, not a fair price** - this folds log variance.
        # `stretch` is in half-band units, so 1.0 is the band's own edge, and
        # that is what makes it comparable across feeds.
        out["fair_variance"] = round(float(readout.fair_variance), 6)
        out["fair_sd"] = round(float(readout.fair_sd), 6)
        out["stretch"] = round(float(readout.stretch), 4)
    interval = readout.covering(0.90)
    if interval is not None:
        # The interval the readout will state at its measured coverage, which
        # is the t-anchored one where it has the residuals and the assumed one
        # otherwise. `source` says which, so a consumer can refuse an assumed
        # band without knowing how the choice is made.
        out["band"] = {
            "low": float(interval.low),
            "high": float(interval.high),
            "coverage": float(interval.coverage),
            "source": str(interval.source),
        }
    return out
