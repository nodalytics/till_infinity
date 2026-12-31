"""Room's market state, said to the operator when it changes.

Read-only: an `Actor` has no `submit_order`. It applies `gates`, the functions room
trades on, to the same scoped gauges, so an alert cannot disagree with room.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from nautilus_trader.common.actor import Actor
from nautilus_trader.config import ActorConfig

from ...utils import topics
from . import actors
from .gates import LongBounds, ShortBounds, fresh, long_gate, short_gate

#: Reasons that are a missing reading or a wrong account, said at once: waiting an hour
#: to report that the desk cannot see the market is the failure this exists to catch.
FAULTS = frozenset({"flush_unmeasured", "btc_unmeasured", "mood_unmeasured", "stale", "margin"})
#: A fault is said once it has held this long: BTC is read every 30 minutes and trusted for
#: 60, so one failed read is a gap of minutes, not a desk that cannot see.
FAULT_HOLD_MS = 15 * 60_000
NAMES = {
    actors.BTC: "BTC", actors.MOOD: "mood", actors.FLUSH: "flush",
    actors.PUMP: "pump", actors.PERPS: "perp list",
}  # fmt: skip
#: A state in the channel's words: what the market is doing, never a rule's threshold.
PUBLIC_LONG = {
    "btc": "BTC down over 30 days",
    "mood": "market mood weak",
    "flush": "after a market-wide flush",
}
PUBLIC_SHORT = {"btc": "market not set up for shorts", "pump": "after a market-wide pump"}
#: After a start, the gauges' first reads take up to a minute; a fault is not said before this.
GRACE_MS = 10 * 60_000


class Watch:
    """The state machine, without the bus: `step` returns the alerts to send."""

    def __init__(
        self,
        venue: str,
        anchor: str,
        long: LongBounds,
        short: ShortBounds | None,
        hold_ms: int,
        started_ms: int,
        spike_rank: float = 0.98,
    ) -> None:
        self.venue, self.anchor = venue, anchor
        self.spike_rank = spike_rank
        self.long, self.short = long, short
        self.hold_ms, self.started_ms = hold_ms, started_ms
        #: What was last said per key: `long`, `short`, `flush_day`, `pump_day`.
        self.said: dict[str, str] = {}
        self.pending: dict[str, tuple[str, int]] = {}

    def state(self) -> bytes:
        return json.dumps(self.said).encode()

    def restore(self, raw: bytes | None) -> None:
        self.said = {str(k): str(v) for k, v in json.loads(raw).items()} if raw else {}

    def step(
        self, gauges: Mapping[str, Mapping | None], now_ms: int, margin_held: str
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        reason, _size, mood, _flush = long_gate(gauges, now_ms, self.long)
        if reason == "mood" and mood is None:
            reason = "mood_unmeasured"
        if self.long.flush_rule and self._day("flush_day", gauges.get(actors.FLUSH), now_ms, out):
            self._covered("long", reason, "flush")
        self._side("long", reason, self._long_words(reason, mood), gauges, now_ms, out)
        self._spike(gauges, now_ms, out)
        if self.short is not None:
            why, detail = short_gate(gauges, now_ms, self.short, margin_held)
            words = (
                ", ".join(NAMES.get(t, t) for t in detail.split(",")) if why == "stale" else detail
            )
            if self._day("pump_day", gauges.get(actors.PUMP), now_ms, out):
                self._covered("short", why, "pump")
            self._side("short", why, words, gauges, now_ms, out)
        return out

    def _covered(self, side: str, reason: str, by: str) -> None:
        """The day alert just said this side's state; it is not said again an hour later."""
        if reason == by:
            self.said[side] = reason
            self.pending.pop(side, None)

    def _spike(self, gauges: Mapping, now_ms: int, out: list) -> None:
        btc = fresh(gauges.get(actors.BTC), now_ms, 1)
        if not self.spike_rank or btc is None or "hour_rank" not in btc:
            return
        move, rank = float(btc["hour_move"]), float(btc["hour_rank"])
        if rank < self.spike_rank or self.said.get("spike") == f"{move:.6f}":
            return
        self.said["spike"] = f"{move:.6f}"
        than = "any hour" if rank >= 1.0 else f"{rank:.0%} of hours"
        size = f"{move:+.1%}".replace("-", "\u2212")
        title = f"⚡ BTC moved {size} in an hour, more than {than} in the last 30 days"
        out.append(self._alert(title, gauges, now_ms, f"spike-{move:.6f}", shared=True))
        out.append(
            self._card(
                f"⚡ BTC moved {size} in an hour",
                "one of the largest hourly moves of the last 30 days",
                gauges, now_ms, claim=f"spike-{move:.6f}",
            )
        )  # fmt: skip

    def _side(
        self, side: str, reason: str, words: str, gauges: Mapping, now_ms: int, out: list
    ) -> None:
        said = self.said.get(side)
        if reason == said:
            self.pending.pop(side, None)
            return
        if reason in FAULTS:
            if now_ms - self.started_ms < GRACE_MS:
                return
            hold = FAULT_HOLD_MS
        else:
            # The first state, and the recovery from a fault that held, are said at once.
            hold = 0 if said is None or said in FAULTS else self.hold_ms
        if hold:
            held = self.pending.get(side)
            if held is None or held[0] != reason:
                self.pending[side] = (reason, now_ms)
                return
            if now_ms - held[1] < hold:
                return
        self.pending.pop(side, None)
        self.said[side] = reason
        out.append(self._alert(self._title(side, reason, words), gauges, now_ms, side))
        if reason not in FAULTS and (side == "long" or reason in PUBLIC_SHORT or not reason):
            out.append(self._side_card(side, reason, gauges, now_ms))

    def _day(self, key: str, payload: Mapping | None, now_ms: int, out: list) -> bool:
        """Says a flush or pump day once; True when it did."""
        live = fresh(payload, now_ms, 48)
        if live is None or not live.get("on") or self.said.get(key) == str(live.get("last")):
            return False
        self.said[key] = str(live.get("last"))
        share = float(live.get("share") or 0.0)
        if key == "flush_day":
            title = (
                f"🌊 Flush: {share:.0%} of small coins fell 10%+ on {live.get('last')}, "
                f"longs stay out until {live.get('until')}"
            )
        else:
            title = (
                f"🚀 Pump: {share:.0%} of small coins rose 10%+ on {live.get('last')}, "
                f"shorts rest until {live.get('until')}"
            )
        out.append(self._alert(title, {}, now_ms, f"{key}-{live.get('last')}", shared=True))
        day, until = live.get("last"), live.get("until")
        if key == "flush_day":
            head = f"🌊 Market-wide flush on {day}: longs stay out until {until}"
        else:
            head = (
                f"🚀 Market-wide pump on {live.get('last')}: shorts rest until {live.get('until')}"
            )
        out.append(self._card(head, "", {}, now_ms, claim=f"{key}-{live.get('last')}"))
        return True

    def _side_card(self, side: str, reason: str, gauges: Mapping, now_ms: int) -> dict[str, Any]:
        """The state for the channel: in words, never the reading a rule gates on."""
        book = "longs" if side == "long" else "shorts"
        if not reason:
            return self._card(f"🟢 {self.venue} {book} back on", "", gauges, now_ms)
        words = (PUBLIC_LONG if side == "long" else PUBLIC_SHORT).get(reason, "")
        mark = "⛔" if side == "long" else "⏸"
        return self._card(f"{mark} {self.venue} {book} paused", words, gauges, now_ms)

    def _card(
        self, head: str, setup: str, gauges: Mapping, now_ms: int, claim: str = ""
    ) -> dict[str, Any]:
        """A channel card. `claim` marks a market-wide one, posted by the first room only."""
        btc = fresh(gauges.get(actors.BTC), now_ms, 1)
        rows = []
        if btc is not None:
            pct = lambda v: f"{float(v):+.1%}".replace("-", "\u2212")  # noqa: E731
            rows.append(("BTC", f"{pct(btc['d30'])} (30d) · {pct(btc['d7'])} (7d)"))
        card = topics.signal(
            close=True, strategy="ROOM", head=head,
            instrument="" if claim else self.anchor, setup=setup, rows=rows,
        )  # fmt: skip
        if claim:
            card["claim"] = claim
        return card

    def _long_words(self, reason: str, mood: float | None) -> str:
        if reason == "mood":
            read = "unread" if mood is None else f"{mood:.0%}"
            return f"mood {read} (needs {self.long.mood_min:.0%})"
        return {
            "flush": "flush stay-away",
            "btc": "BTC down over 30 days",
            "flush_unmeasured": "flush",
            "btc_unmeasured": "BTC",
            "mood_unmeasured": "mood",
        }.get(reason, reason)

    def _title(self, side: str, reason: str, words: str) -> str:
        book = "longs" if side == "long" else "shorts"
        if reason in FAULTS and reason != "margin":
            return f"⚠️ {self.venue} market reading missing: {words}, {book} wait"
        if not reason:
            return f"🟢 {self.venue} {book} open"
        if side == "long":
            return f"⛔ {self.venue} longs closed: {words}"
        return f"⏸ {self.venue} shorts resting: {words}"

    def _alert(
        self, title: str, gauges: Mapping, now_ms: int, key: str, shared: bool = False
    ) -> dict[str, Any]:
        """`shared` is a market-wide finding both rooms read: it names no instrument and its
        `ref` is the finding, so the repeat check keeps the first room's and drops the other's."""
        btc = fresh(gauges.get(actors.BTC), now_ms, 1)
        m = fresh(gauges.get(actors.MOOD), now_ms, 1)
        parts = []
        if btc is not None:
            parts.append(f"BTC {float(btc['d30']):+.1%} 30d · {float(btc['d7']):+.1%} 7d")
        if m is not None and m.get("mood") is not None:
            parts.append(f"mood {float(m['mood']):.0%}")
        return topics.alert(
            shape="trade",
            title=title,
            body=" · ".join(parts),
            source="room",
            instrument="" if shared else self.anchor,
            icon="none",
            # A state change's own identity, or the repeat check drops a second in its window.
            ref=key if shared else f"market-{key}-{now_ms}",
        )


def trip_reading(name: str, reading: str, rejected: int) -> str:
    """The reading an alert may carry: a rejects trip's names the exchange's own reply, which
    stays in the log."""
    return f"{rejected} rejects in a row" if name == "rejects" else reading


def trip_alert(anchor: str, book: str, reading: str, action: str, reset: str) -> dict[str, Any]:
    """A kill switch that tripped, to the DM: which book, the reading, what it does and when
    it lifts."""
    venue = anchor.rsplit(".", 1)[-1].title()
    return topics.alert(
        shape="trade",
        title=f"🛑 {venue} {book} kill switch: {reading}",
        body=f"{action}, resets {reset}",
        source="room",
        level="warning",
        instrument=anchor,
        icon="none",
        ref=f"trip-{book}-{reading}",
    )


def claimed(cache: Any, payload: dict[str, Any]) -> bool:
    """Whether another room already posted this market-wide card; claims it if not. Signal
    cards skip the repeat check, and both rooms read the same market."""
    key = payload.pop("claim", "")
    if not key:
        return False
    slot = f"room.market.card.{key}"
    if cache.get(slot):
        return True
    cache.add(slot, b"1")
    return False


class MarketWatchConfig(ActorConfig, frozen=True):
    #: The hosting room's id, as its gauges are scoped.
    scope: str = ""
    venue: str = ""
    #: The room's BTC instrument, which routes the alert beside the room's own.
    anchor: str = ""
    flush_rule: bool = True
    btc_filter: bool = True
    bounce_size: float = 1.0
    mood_min: float = 0.35
    shorts: bool = False
    short_btc_min: float = -0.20
    short_btc_max: float = 0.0
    short_stale_hours: float = 2.0
    perp_margin: str = "isolated"
    #: The perp venue whose margin mode the short side needs, as `margin_key` takes it.
    perp_venue: str = ""
    every_min: float = 5.0
    #: BTC's last hour outranking this share of the 30 days before it is said; 0 is off.
    spike_rank: float = 0.98
    hold_min: float = 60.0


class MarketWatch(Actor):
    """Hears the room's gauges and says each change of its market state on `ALERTS`."""

    def __init__(self, config: MarketWatchConfig) -> None:
        super().__init__(config)
        self._cfg = config
        self.gauges: dict[str, Mapping] = {}
        self.watch: Watch | None = None

    def _key(self) -> str:
        return f"room-watch-{self._cfg.scope}"

    def on_start(self) -> None:
        c = self._cfg
        short = (
            ShortBounds(c.short_btc_min, c.short_btc_max, c.short_stale_hours, c.perp_margin)
            if c.shorts
            else None
        )
        self.watch = Watch(
            c.venue,
            c.anchor,
            LongBounds(c.flush_rule, c.btc_filter, c.bounce_size, c.mood_min),
            short,
            int(c.hold_min * 60_000),
            self.clock.timestamp_ns() // 1_000_000,
            c.spike_rank,
        )
        self.watch.restore(self.cache.get(self._key()))
        for topic in (actors.MOOD, actors.BTC, actors.FLUSH, actors.PUMP, actors.PERPS):
            self.msgbus.subscribe(topic=actors.channel(topic, c.scope), handler=self._taker(topic))
        self.clock.set_timer(
            name=f"room-watch-{self.id}",
            interval=timedelta(minutes=c.every_min),
            callback=lambda _event: self.check(),
        )

    def on_stop(self) -> None:
        self.clock.cancel_timers()

    def _taker(self, topic: str):
        def take(payload: Mapping) -> None:
            self.gauges[topic] = payload

        return take

    def check(self) -> None:
        if self.watch is None:
            return
        raw = self.cache.get(topics.margin_key(self._cfg.perp_venue))
        held = raw.decode() if raw else "unread"
        now = self.clock.timestamp_ns() // 1_000_000
        try:
            said = self.watch.step(self.gauges, now, held)
        except Exception as exc:
            self.log.warning(f"room market watch: could not read the state: {exc}")
            return
        for payload in said:
            if not claimed(self.cache, payload):
                topics.publish(self, topics.ALERTS, payload)
        if said:
            self.cache.add(self._key(), self.watch.state())
