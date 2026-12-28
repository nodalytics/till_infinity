"""Alerts out, as a Nautilus Actor.

**Named for what it does, and not `Notifier`.** `notifier.Notifier` is the
contract a *destination* implements - `TelegramNotifier`, `DiscordNotifier` -
and this is the one component that reads the bus and decides what reaches them.
Two classes of that name in one package made a reader resolve which by import
path; `actor.py` said even less, and `node/persistence/actor.py` already had it.

A sink, which is why this is an Actor and not a venue client: a venue brings
external data *in* and this takes our own events *out*. There is no
`ExecutionClient` for Telegram.

**It must not be able to stop the node.** A notifier that raises inside a
handler takes the handler down with it, and the handler is on the path that
decides trades - so every send is wrapped, every failure is counted, and a
destination that is down produces a tally rather than an exception. An alert
is worth less than the desk it is about. That is also why delivery failure
reaches `degrade()` and never `fault()`: DEGRADED is where a component says it
has stopped working, and a desk that halts because Telegram is down has the
priority backwards.

**Sending is not awaited on the hot path.** Telegram is a network call of
unknown duration and Actor handlers run in the node's event loop, so a send
is scheduled and the handler returns. `notifications.delivery.notify` already
retries with backoff; this does not reimplement that.

**Nothing here sleeps or starts a thread.** The cooldown and the hourly
ceiling are read off `self.clock` when a message arrives rather than counted
down by a timer, which is what makes them behave in a backtest: a window
measured against `time.time()` inside a 2019 replay is a window that never
closes, and every alert looks like the first of its kind.

**This replaced `notifications/service.py:listen`**, retired to
`research/retire/notifications/` on 2026-11-01. What the loop did besides
looping came here rather than retiring with it - `Filter`, `from_message` and
the `notifications.delivered` effect - because each one was the only thing
standing between a trading alarm and nobody reading it.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from nautilus_trader.common.actor import Actor
from nautilus_trader.common.config import ActorConfig

from till_infinity.utils import effects, topics

if TYPE_CHECKING:
    from collections import OrderedDict

    from .filters import Filter
    from .models import Delivery
    from .signals import Guard

#: Levels, mirroring `notifications.models.Level` without importing it at
#: module scope - the package is a separate concern and an Actor that cannot
#: be constructed without it is harder to test than it needs to be.
INFO, WARNING, CRITICAL = 0, 1, 2

#: Always on. Every trading alarm this desk raised was dropped before delivery
#: for weeks, and nothing said so. Declared where the per-alert path runs,
#: which is here: `delivery.notify` is also callable by hand, so a firing
#: there would not mean the bus path works.
effects.declare("notifications.delivered", enabled=True)

#: The `on_save` key holding the cooldown window.
STATE_DEDUPE = "dedupe"


#: How often the delivery tally is reported, in seconds. Five minutes, as
#: `statespace.actor.TALLY_EVERY` uses for the same reason: often enough to
#: notice a destination that has gone, rare enough not to be the log.
TALLY_EVERY = 300.0


def why_dropped(reason: str) -> str:
    """The filter's reason as one tally word: `shape`, `interval`, `repeat` or `hourly cap`."""
    if reason.startswith("shape"):
        return "shape"
    if "floor" in reason:
        return "interval"
    if reason.startswith("same finding"):
        return "repeat"
    return "hourly cap" if "this hour" in reason else "other"


def tally_reading(
    sent: int, dropped: int, failed: dict[str, int], why: dict[str, int] | None = None
) -> tuple[str, bool] | None:
    """The delivery line and whether it is urgent, or `None` when nothing came.

    A free function because `log` is read-only on the Cython `Actor` and
    cannot be replaced in a test - the same reason `feed_reading` in the MT5
    data client is one. **The wording is the diagnostic**, so the wording is
    what is asserted.

    **The case worth seeing is `dropped` with no `sent`.** That is an alert
    the desk raised, accepted onto the bus, and refused by the filter before
    any destination saw it - which is how `NOTIFY_SHAPES` once discarded every
    statespace alert while the path itself worked, and how a payload carrying
    `shape` outside `fields` is dropped as `shape '' not in [...]` with
    nothing said where it was published.

    A quiet desk returns `None`: saying "0 sent" every five minutes would make
    the tally the log rather than a reading in it.
    """
    if not (sent + dropped + sum(failed.values())):
        return None
    reasons = ", ".join(f"{k} {v}" for k, v in sorted((why or {}).items()))
    line = (
        f"notifications: {sent} sent, {dropped} dropped"
        + (f" ({reasons})" if reasons else "")
        + (f", failures {failed}" if failed else "")
    )
    if sent:
        return line, False
    return f"{line} - every alert was refused before a destination saw it", True


class AnnouncerConfig(ActorConfig, frozen=True):
    """What to send, and what not to.

    Every field is a scalar or a tuple of them, so the config survives
    `ImportableActorConfig` - a `TradingNodeConfig` carries an importable
    config and not an instance, and an actor that can only be built by hand
    cannot go in one.

    `minimum_level` exists because an alert per event is an alert nobody
    reads. The bus carries a notice per touched bar; a person wants the ones
    that change what they would do.
    """

    #: **Only `alerts` carries notifications.** `news.events`,
    #: `screen.sessions` and `screen.volatile` are published and unread, and
    #: each is a state snapshot with no `title` - subscribing to the three
    #: adds ~1,600 titleless messages a day, delivers none of them, and leaves
    #: the tally reading "refused before a destination saw it" for good.
    topics: tuple[str, ...] = ("alerts",)
    #: A level name or its ordinal; read through `models.read_level`, because
    #: the node passes `ALERTS_MINIMUM_LEVEL` through unparsed.
    minimum_level: int | str = WARNING
    #: Drop a repeat of the same finding within this many seconds. A feed that
    #: has stopped produces one alert per poll otherwise, which is how an
    #: alerting channel becomes something people mute.
    #:
    #: This sets `Filter.cooldown`, and overrides `NOTIFY_COOLDOWN_S`, because
    #: a node that assembles the actor should not also have to set an
    #: environment variable to say how quiet it wants to be. One memory rather
    #: than two: this actor used to keep its own title-keyed `_seen` dict
    #: beside the filter's own, which is two answers to one question - and the
    #: dict had no bound, so a node running for a month held every alert title
    #: it had ever sent.
    #: `None` keeps whatever `NOTIFY_COOLDOWN_S` set, which is the behaviour a
    #: deploy expects from a variable it wrote. A number overrides it.
    dedupe_seconds: float | None = None
    #: Consecutive alerts where **no** channel accepted delivery before the
    #: actor degrades. Three rather than one: `send_one` already retries a
    #: transient failure, so one undelivered alert is a provider having a bad
    #: minute and three in a row is a path that is down.
    degrade_after: int = 3


class Announcer(Actor):
    """Subscribes to our own topics and sends what passes the filters."""

    def __init__(self, config: AnnouncerConfig) -> None:
        super().__init__(config)
        from .models import read_level

        self._cfg = config
        #: The level gate as a number. A config built by hand is not validated,
        #: and `node/live.py` hands this the raw `ALERTS_MINIMUM_LEVEL`, so
        #: comparing a payload's level against it directly raised `TypeError`
        #: inside the handler and counted every alert as a prepare failure.
        level = read_level(config.minimum_level)
        self._floor = int(level)
        #: **The wording is the diagnostic**, as `tally_reading` says of its own.
        #: The start line is the only place that proves which floor was read, and
        #: `level 1 and above` asks the reader to carry the mapping.
        self._floor_name = level.name
        self._sent = 0
        self._dropped = 0
        #: Filter drops by `why_dropped` kind, for the tally.
        self._why: dict[str, int] = {}
        self._silent: dict[str, int] = {}
        self._failed: dict[str, int] = {}
        #: Alerts in a row that reached nobody. Drives `degrade`/`resume`.
        self._undelivered = 0
        self._send: Callable[[Any], Any] | None = None
        self._filter: Filter | None = None
        self._signal_shapes: frozenset[str] = frozenset()
        self._guard: Guard | None = None
        #: One bound handler per topic, built once. **`msgbus.subscribe`
        #: deduplicates on `(topic, handler, priority)` and a fresh
        #: `partial` is never equal to the last one**, so building these in
        #: `on_start` meant a stop/start cycle subscribed twice and every
        #: later alert was delivered twice.
        self._handlers: dict[str, Callable[[Any], None]] = {
            topic: partial(self.on_alert, topic) for topic in config.topics
        }

    # ------------------------------------------------------------- lifecycle

    def on_start(self) -> None:
        # Imported here: a node that sends nowhere should still start, and a
        # missing destination configuration is not a reason the desk cannot
        # trade.
        from . import Settings, notify

        # The credentials are read once and bound to the sender. `notify`
        # reads the environment itself when it is handed nothing, which on
        # this path meant one parse per alert - and with `TELEGRAM_AUTO_CHATS`
        # set, one extra `getUpdates` round trip per alert, because discovery
        # caches into the `Settings` object it was given and that object was
        # thrown away each time.
        self._send = partial(notify, settings=Settings.from_env())
        # The delivery policy `listen` carried. It is here rather than
        # reimplemented because `Filter` is what lets a `critical` past the
        # shape gate, and that gate silently discarded every trading alarm this
        # desk raised until 2026-09-12.
        if self._filter is None:  # `on_load` may have restored one already
            self._filter = self._build_filter()
        self._start_signals()
        self.log.info(
            f"notifications: accepting {self._filter.describe()}, "
            f"level {self._floor_name} and above"
        )
        for topic in self._cfg.topics:
            # `topics.subscribe` is `msgbus.subscribe`. The first version
            # called `self.subscribe_data_dict`, **which is not a Nautilus
            # method** - this actor would have raised on start, and nothing
            # caught it because nothing started one.
            #
            # The bus hands the handler the payload alone, so the topic is
            # bound into the handler rather than passed.
            topics.subscribe(self, topic, self._handlers[topic])
            self.log.info(f"notifying on {topic}")

        # **Say what was delivered, periodically.**
        #
        # A successful send logged nothing: `_record` counts it and returns,
        # and only a *failure* is logged. `on_stop` reports the tally and a
        # live desk never stops. So the three states a reader cares about -
        # sent, dropped by the filter, and failed at the destination - were
        # indistinguishable from each other and from no alert at all.
        #
        # That cost a day on 2026-11-06: one statespace proposal was made,
        # nothing appeared in the log, and there was no way to tell whether
        # the message had gone to Telegram or been dropped before it. A
        # component whose whole job is telling someone things could not say
        # whether it had told anyone anything.
        self.clock.set_timer(
            name="notifications-tally",
            interval=timedelta(seconds=TALLY_EVERY),
            callback=lambda _event: self._say_tally(),
        )

    def on_stop(self) -> None:
        """Say what was done with the alerts.

        The subscription is left in place. It belongs to the bus rather than
        to a data engine, so nothing unsubscribes it on our behalf - and
        `on_alert` refuses to deliver unless the component is running or
        degraded, which is the same guard an engine would apply and does not
        depend on a stop hook having run.
        """
        self.log.info(
            f"notifications: {self._sent} sent, {self._dropped} dropped"
            + (f", failures {self._failed}" if self._failed else "")
        )

    def _say_tally(self) -> None:
        """Log what `tally_reading` makes of the counters, or nothing."""
        self._flush_signals()
        said = tally_reading(self._sent, self._dropped, self._failed, self._why)
        if said is None:
            return
        line, urgent = said
        if urgent:
            self.log.warning(line)
        else:
            self.log.info(line)

    def on_resume(self) -> None:
        """Nothing to redo.

        The subscription survived the degrade - the actor kept receiving and
        kept trying, which is how it noticed delivery had come back. Declared
        rather than inherited because the inherited one logs a warning saying
        resume is not implemented, and an alerting path that warns about
        itself every time it recovers is noise over the thing it is for.
        """

    def on_degrade(self) -> None:
        """Nothing to tear down; `_reconcile` has already said why."""

    def on_reset(self) -> None:
        """Forget the tally and the cooldown window.

        A reset is "pretend this never ran", and a window kept across one
        would suppress the first alert of the next run for up to
        `dedupe_seconds`.
        """
        self._sent = 0
        self._dropped = 0
        self._undelivered = 0
        self._failed.clear()
        # `_silent` too: it decides which drops get said, so a reset that left
        # it would silence the first drop of every kind the last run had seen.
        self._silent.clear()
        self._why.clear()
        self._filter = None
        self._guard = None

    def on_dispose(self) -> None:
        """Nothing to release.

        Deliberate, and the reason is the design: `notify` opens an
        `httpx.AsyncClient` per send and closes it in the same `async with`,
        so this actor owns no socket, no session and no thread. The executor
        it queues onto is the kernel's and the kernel disposes of it.
        """

    # ----------------------------------------------------------- persistence

    def on_save(self) -> dict[str, bytes]:
        """The cooldown window, so a restart is not a reason to re-alert.

        A node that restart-loops forgets what it has already said and sends
        the same alarm on every boot, which is how an alerting channel becomes
        one people mute - the failure the cooldown exists for, arriving by a
        different road.

        JSON of plain rows rather than a packed dataclass, so the stored shape
        names no class of ours and cannot be broken by moving one.

        The tally is not saved. It answers "what has this run done", and a
        counter that survives a restart cannot say whether the process did.
        """
        if self._filter is None:
            return {}
        rows = [[*key, when] for key, when in self._filter._sent.items()]
        return {STATE_DEDUPE: json.dumps(rows).encode()}

    def on_load(self, state: dict[str, bytes]) -> None:
        """Restore the cooldown window written by `on_save`.

        Never raises. A state file this cannot read is a reason to start with
        an empty window - which costs one repeated alert - and not a reason
        the node cannot start.
        """
        from collections import OrderedDict

        raw = state.get(STATE_DEDUPE)
        if not raw:
            return
        try:
            rows = json.loads(raw.decode())
            window = OrderedDict(
                (tuple(str(part) for part in row[:-1]), float(row[-1])) for row in rows
            )
        except (ValueError, TypeError, IndexError, AttributeError) as exc:
            self.log.warning(f"notifications: could not read the saved cooldown window: {exc}")
            return
        self._filter = self._build_filter(window)
        self.log.info(f"notifications: restored {len(window)} finding(s) in the cooldown window")

    def _build_filter(self, window: OrderedDict | None = None) -> Filter:
        """The delivery policy, from the environment and then this config.

        **`dedupe_seconds=None` means "keep whatever `NOTIFY_COOLDOWN_S` set"**
        on both paths. Passing it through unconditionally left `cooldown=None`,
        and the first comparison against it raised.
        """
        from .filters import Filter

        built = Filter.from_env()
        if self._cfg.dedupe_seconds is not None:
            built = replace(built, cooldown=self._cfg.dedupe_seconds)
        return built if window is None else replace(built, _sent=window)

    # -------------------------------------------------------------- delivery

    def on_alert(self, topic: str, payload: dict[str, Any]) -> None:
        """One bus message. Never raises, whatever the payload looks like."""
        try:
            self._reconcile()
            if not (self.is_running or self.is_degraded):
                # Still subscribed while stopped: this subscription is the
                # bus's own rather than a data engine's, so nothing else
                # checks the component's state before calling us.
                self._dropped += 1
                return
            from .signals import is_signal

            if is_signal(payload):
                self._on_signal(topic, payload)
                return
            if not self._wanted(payload):
                self._dropped += 1
                return
            self._schedule(topic, payload)
        except Exception as exc:
            self._failed["prepare"] = self._failed.get("prepare", 0) + 1
            self.log.warning(f"notifications: could not prepare an alert: {exc}")

    # --------------------------------------------------------------- signals

    def _start_signals(self) -> None:
        from .signals import Guard, per_hour_from_env, shapes_from_env

        self._signal_shapes = shapes_from_env()
        if self._guard is None:
            self._guard = Guard(per_hour_from_env())
        shown = ", ".join(sorted(self._signal_shapes)) or "none"
        self.log.info(f"notifications: signals {shown}, max {self._guard.per_hour}/hour")

    def _on_signal(self, topic: str, payload: dict[str, Any]) -> None:
        """Past the alert filter and its cap: a shape switch, then the signals' own guard."""
        shape = str(payload["fields"]["shape"])
        if shape not in self._signal_shapes:
            self._dropped += 1
            self._quiet("signals switched off", f"{shape} is not in NOTIFY_SIGNALS")
            return
        if self._guard is None:
            self._start_signals()
        guard = cast("Guard", self._guard)
        signal = payload["signal"]
        head = " · ".join(str(p) for p in (signal.get("head"), signal.get("strategy")) if p)
        if guard.accept(head, self._clock_seconds()):
            self._schedule(topic, payload)
            return
        self.log.info(
            f"notifications: signal held by the hourly limit, {len(guard.held)} waiting"
            f" for one summary, {guard.coalesced} held in all: {head}"
        )

    def _flush_signals(self) -> None:
        """Post the held signals as one message once the hour has room."""
        if self._guard is None or not (self.is_running or self.is_degraded):
            return
        held = self._guard.summary(self._clock_seconds())
        if held is None:
            return
        head, rows = held
        payload = topics.signal(strategy="", head=head, instrument="", notes=rows)
        self._schedule(topics.ALERTS, payload)

    def _reconcile(self) -> None:
        """Make the component state say whether delivery is working.

        **On the bus thread, not in `_deliver`.** `_deliver` runs on the
        kernel's `ThreadPoolExecutor`, and a component state transition from a
        pool thread is a write to the node's own state machine that nothing
        else is synchronised against. The counter is written there and read
        here, which is the one direction that is safe.

        `degrade`, never `fault`. FAULTED is where a component goes when the
        node should stop trusting it; a dead Telegram webhook is not that, and
        DEGRADED leaves the actor running - which is what lets it notice that
        delivery came back.
        """
        if self._undelivered >= self._cfg.degrade_after and self.is_running:
            self.log.error(f"notifications: {self._undelivered} alert(s) reached nobody")
            self.degrade()
        elif self._undelivered == 0 and self.is_degraded:
            self.log.info("notifications: delivery recovered")
            self.resume()

    def _wanted(self, payload: dict[str, Any]) -> bool:
        """Decided on the handler, in arrival order.

        The filters are stateful - a cooldown and an hourly ceiling - so they
        run where the messages are still ordered, and only the send goes to
        the executor.
        """
        if not str(payload.get("title") or "").strip():
            self._quiet("no title", "an alert with no title has nothing to deliver")
            return False
        if self._level(payload) < self._floor and not self._unfiltered(payload):
            # **Said out loud, because this drop was silent and cost a
            # diagnosis.** `_quiet` was written on 2026-11-08 for exactly this
            # shape of failure and was never wired into the two returns here,
            # so on 2026-11-09 the first fill this desk ever took moved the
            # tally to `1 sent, 3 dropped` with no reason anywhere.
            self._quiet(
                "below the minimum level",
                f"{self._level(payload)} < {self._floor} and "
                f"{self._shape(payload)!r} is not a shape the floor skips",
            )
            return False
        # Interest, repeats and the hourly ceiling, on the clock the node is
        # running on: `Filter` falls back to `time.time()`, which in a
        # backtest is the wrong decade and makes every alert the first one.
        if self._filter is None:
            return True
        when = self._clock_seconds()
        if reason := self._filter.rejects(payload, when):
            kind = why_dropped(reason)
            self._why[kind] = self._why.get(kind, 0) + 1
        return self._filter.accept(payload, when=when)

    def _shape(self, payload: dict[str, Any]) -> str:
        """The payload's shape, by the filter's own derivation.

        Through `Filter.key` rather than reading `fields["shape"]` here: the
        key falls back to the **source** when a payload carries no shape, and
        a second derivation that did not would disagree on exactly the alerts
        trading publishes - which is the off-by-a-word that discarded every
        trading alarm this desk raised before 2026-09-12.
        """
        if self._filter is not None:
            return self._filter.key(payload)[0].lower()
        fields = payload.get("fields") or {}
        source = str(payload.get("source") or "").split("/")[0]
        return str(fields.get("shape") or source).lower()

    def _unfiltered(self, payload: dict[str, Any]) -> bool:
        """Whether the minimum level simply does not apply to this shape.

        A trade is not a reading: `minimum_level` is a volume control for a
        bus that carries a notice per touched bar, and there are a handful of
        trades a day. See `filters.UNFILTERED`.
        """
        from .filters import UNFILTERED

        return self._shape(payload) in UNFILTERED

    def _level(self, payload: dict[str, Any]) -> int:
        """The payload's level as a number.

        **The bus carries the level as a word, not an integer.**
        `Notification.to_dict` writes `"level": "CRITICAL"` and every trading
        alarm publishes `"critical"`, so the `int(payload["level"])` this used
        to do raised `ValueError` on every real alert. Measured against a
        started actor on a real `MessageBus`: publishing `{"title": "x",
        "level": "critical"}` gave `tally == {"sent": 0, "dropped": 0,
        "prepare": 1}` - the alarm counted as a parsing failure and gone.

        `models.read_level` and not `Level.parse`, and the same call
        `from_message` makes, so this gate and the message that gets built
        cannot disagree about what a payload says. The first fix was here
        alone, and an unreadable level then passed this gate and raised
        `ValueError` inside `from_message` on the executor instead: the drop
        moved one method along and the tally changed from `prepare` to
        `ValueError`.
        """
        from .models import read_level

        return int(read_level(payload.get("level")))

    def _clock_seconds(self) -> float:
        return self.clock.timestamp_ns() / 1e9

    def _schedule(self, topic: str, payload: dict[str, Any]) -> None:
        """Hand the send to the executor so the handler returns immediately.

        **`queue_for_executor`, not `create_task`.** `Actor` has no
        `create_task` - that is on `LiveExecutionClient` - so the first version
        of this would have raised `AttributeError` on the first alert. The
        executor takes a *sync* callable and runs it sequentially, which is why
        `_deliver` is not a coroutine: a send that blocks for an unknown time
        belongs off the event loop either way, and the executor is where
        Nautilus puts that work.

        In a backtest it runs immediately, which is the right behaviour - a
        measurement should not depend on whether an alert was delivered. A
        live kernel registers a `ThreadPoolExecutor` before it starts the
        actors, so in production the send is on a pool thread with no event
        loop of its own, which is what makes `_emit`'s `asyncio.run` safe.
        """
        if self._send is None:
            # Counted rather than returned on: an alert that passed every gate
            # and then vanished is the failure this package exists around.
            self._dropped += 1
            self._quiet("no sender", "the actor has no sender bound - it was never started")
            return
        self.queue_for_executor(self._deliver, (topic, payload))

    def _deliver(self, topic: str, payload: dict[str, Any]) -> None:
        """Build the notification and send it. Off the handler's thread.

        `from_message` rather than a hand-built `Notification`, which is the
        gap this closed: the hand-built one carried title, body, level and
        source and dropped `fields`, `url` and `image` on the floor - so an
        alert's instrument, its link and its chart never left the bus, and the
        untrusted-payload checks on the picture had no caller.
        """
        from . import from_message
        from .signals import is_signal, lines, render

        try:
            message = from_message(payload)
            if message is None:  # pragma: no cover - `_wanted` requires a title
                return
            if is_signal(payload):
                text = lines(payload["signal"])
                message = replace(message, html=render(payload["signal"]), body="\n".join(text[1:]))
            message = replace(
                message,
                # The event's own time where the payload carries one. A
                # delivery delayed by a retry would otherwise be stamped with
                # the retry rather than the event.
                at=float(payload.get("at") or self._clock_seconds()),
                # `listen` took this from the bus message's own source;
                # Nautilus's bus does not carry one, so the topic is the
                # nearest true thing and beats an empty string.
                source=message.source or topic,
            )
            self._record(self._emit(message, signal=is_signal(payload)), message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._note(type(exc).__name__, str(exc))

    def _quiet(self, kind: str, detail: str) -> None:
        """Say a *drop* once, loudly, without counting it as a failure.

        Separate from `_note` because that increments `_undelivered` and drives
        `degrade`, and an alert nothing wanted is not a path that is down.

        **Why this exists:** on 2026-11-08 the tally read `0 sent, 1 dropped`
        for hours and the reason was logged at debug only, so with a fill
        expected that night there was no way to tell a filtered alert from a
        broken Telegram token. The same shape of silence cost two diagnoses
        the same weekend.
        """
        self._silent[kind] = self._silent.get(kind, 0) + 1
        if self._silent[kind] in (1, 10, 100) or self._silent[kind] % 100 == 0:
            self.log.warning(f"notifications: {self._silent[kind]} dropped by {kind}: {detail}")

    def _record(self, deliveries: list[Delivery], message: object = None) -> None:
        """Count what the fan-out actually achieved.

        **It used to count the attempt.** `_emit` discarded `notify`'s return
        value, so an alert whose every channel reported a dead webhook landed
        in the tally as `sent` - the reading that is supposed to say whether
        anybody was told said yes, and `degrade` could never trip.
        """
        if not deliveries:
            # No channel is configured, or none takes this level. A desk with
            # no Telegram set up is deliberately quiet rather than broken, so
            # this is a drop and not a failure - but it is said out loud once,
            # because a desk expecting a fill cannot tell that from a dead
            # token.
            self._dropped += 1
            self._quiet(
                "no-destination",
                f"level={getattr(message, 'level', '?')} source={getattr(message, 'source', '?')}"
                " - no channel accepted it: either none is configured or none takes this level",
            )
            return
        if any(d.ok for d in deliveries):
            self._sent += 1
            self._undelivered = 0
            effects.fired("notifications.delivered")
            return
        self._note("undelivered", "; ".join(d.detail for d in deliveries if d.detail))

    def _note(self, kind: str, detail: str) -> None:
        """Record a failure, loudly the first time and rarely after that."""
        self._undelivered += 1
        self._failed[kind] = self._failed.get(kind, 0) + 1
        # Counted and logged occasionally rather than per failure: a
        # destination that is down would otherwise fill the log with the same
        # line, which is the pattern the cooldown exists to avoid.
        if self._failed[kind] in (1, 10, 100) or self._failed[kind] % 100 == 0:
            self.log.warning(f"notifications: {self._failed[kind]} failure(s) of {kind}: {detail}")

    @property
    def tally(self) -> dict[str, int]:
        """Sent, dropped and failed - the reading a report wants."""
        return {"sent": self._sent, "dropped": self._dropped, **self._failed}

    def _emit(self, message: object, *, signal: bool = False) -> list[Delivery]:
        """Send one notification, awaiting the sender if it is a coroutine.

        The destinations are async - a webhook is a network call - and the
        executor is sync, so the coroutine is driven here. `asyncio.run` rather
        than a shared loop, because this runs on an executor thread that has no
        loop of its own and a loop borrowed from the node would be the node's
        loop doing a blocking network call.
        """
        import inspect

        sent = self._send(message, signal=signal)  # type: ignore[misc]
        if inspect.isawaitable(sent):
            sent = asyncio.run(sent)
        return list(sent or [])
