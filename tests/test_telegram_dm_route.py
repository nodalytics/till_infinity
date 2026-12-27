"""Telegram's two routes: trade signals to the channel, everything else to the operator's DM.

Each test publishes on a real `MessageBus` through the `Announcer`, the real `notify` and the
real `TelegramNotifier`, and records the `chat_id` of every Bot API call at `Notifier.post`, the
last step before the network. A wrong route is a signal in a private chat or an alert in a
public channel, and both are silent from the desk's side: every send still reports ok.
"""

from __future__ import annotations

import os
from typing import Any

import httpx
import pytest
from nautilus_trader.common.component import TestClock
from nautilus_trader.test_kit.stubs.component import TestComponentStubs

from till_infinity.notifications import Level, Settings
from till_infinity.notifications.announcer import Announcer, AnnouncerConfig
from till_infinity.notifications.notifier import Notifier
from till_infinity.utils import topics

CHANNEL = "-1009990001"
DM = "424242"


def signal(n: int = 0) -> dict[str, Any]:
    return topics.signal(strategy="room", head=f"🟢 BUY · C{n}/USDT", instrument=f"C{n}USDT")


def closed() -> dict[str, Any]:
    return topics.signal(
        strategy="room", head="🔴 CLOSED · C0/USDT", instrument="C0USDT", close=True
    )


def alert(title: str, shape: str = "level", level: str = "warning") -> dict[str, Any]:
    return topics.alert(shape=shape, title=title, level=level, instrument=title)


@pytest.fixture
def posts(monkeypatch) -> list[tuple[str, str]]:
    """(chat_id, bold title) for every message the notifiers post."""
    seen: list[tuple[str, str]] = []

    async def post(self: Notifier, url: str, payload: dict[str, Any]) -> httpx.Response:
        assert url.endswith("/sendMessage"), url
        head = str(payload["text"]).split("<b>", 1)[1].split("</b>", 1)[0]
        seen.append((str(payload["chat_id"]), head))
        return httpx.Response(200, json={"ok": True}, request=httpx.Request("POST", url))

    monkeypatch.setattr(Notifier, "post", post)
    return seen


def desk(monkeypatch, **env: str):
    """A started Announcer reading its destinations and caps from `env` alone."""
    for name in [k for k in os.environ if k.startswith(("NOTIFY_", "TELEGRAM_", "DISCORD_"))]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:test")
    monkeypatch.setenv("TELEGRAM_CHAT_IDS", f"signals={CHANNEL}")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    actor = Announcer(AnnouncerConfig(minimum_level=1))
    bus = TestComponentStubs.msgbus()
    clock = TestClock()
    clock.set_time(1_700_000_000_000_000_000)
    actor.register_base(
        portfolio=TestComponentStubs.portfolio(),
        msgbus=bus,
        cache=TestComponentStubs.cache(),
        clock=clock,
    )
    actor.start()
    return actor, bus


def publish(bus, *payloads: dict[str, Any]) -> None:
    for payload in payloads:
        bus.publish(topic=topics.ALERTS, msg=payload)


class TestRoutes:
    def test_with_a_dm_signals_go_only_to_the_channel_and_alerts_only_to_the_dm(
        self, monkeypatch, posts
    ):
        _, bus = desk(monkeypatch, TELEGRAM_DM_CHAT_IDS=f"me={DM}")
        publish(bus, signal(), alert("drift up", shape="drift"), closed(), alert("filled", "trade"))
        assert posts == [
            (CHANNEL, "🟢 BUY · C0/USDT"),
            (DM, "drift up"),
            (CHANNEL, "🔴 CLOSED · C0/USDT"),
            (DM, "filled"),
        ]

    def test_the_control_without_a_dm_both_go_to_the_channel(self, monkeypatch, posts):
        _, bus = desk(monkeypatch)
        publish(bus, signal(), alert("drift up", shape="drift"))
        assert [chat for chat, _ in posts] == [CHANNEL, CHANNEL]

    def test_every_listed_dm_gets_the_alert_and_none_gets_the_signal(self, monkeypatch, posts):
        _, bus = desk(monkeypatch, TELEGRAM_DM_CHAT_IDS=f"{DM}, other=777")
        publish(bus, alert("drift up", shape="drift"), signal())
        assert sorted(posts[:2]) == [(DM, "drift up"), ("777", "drift up")]
        assert posts[2:] == [(CHANNEL, "🟢 BUY · C0/USDT")]


class TestCaps:
    def test_the_alert_cap_spends_on_the_dm_and_the_channel_still_gets_signals(
        self, monkeypatch, posts
    ):
        """One alert an hour: the second alert is refused, the signals after it are not."""
        _, bus = desk(
            monkeypatch,
            TELEGRAM_DM_CHAT_IDS=DM,
            NOTIFY_SHAPES="level",
            NOTIFY_MAX_PER_HOUR="1",
        )
        publish(bus, alert("level 1"), alert("level 2"), signal(1), signal(2))
        assert posts == [
            (DM, "level 1"),
            (CHANNEL, "🟢 BUY · C1/USDT"),
            (CHANNEL, "🟢 BUY · C2/USDT"),
        ]

    def test_the_signal_guard_is_unchanged_by_the_dm(self, monkeypatch, posts):
        actor, bus = desk(monkeypatch, TELEGRAM_DM_CHAT_IDS=DM, NOTIFY_SIGNALS_PER_HOUR="1")
        publish(bus, signal(1), signal(2), alert("level 1"))
        assert [chat for chat, _ in posts] == [CHANNEL, DM]
        assert actor._guard.coalesced == 1

    def test_a_level_suffix_on_the_dm_filters_alerts_there(self, monkeypatch, posts):
        """The control: the critical alert behind the warning one still reaches the DM."""
        _, bus = desk(monkeypatch, TELEGRAM_DM_CHAT_IDS=f"me={DM}|critical")
        publish(bus, alert("warned"), alert("down", level="critical"))
        assert posts == [(DM, "down")]


def test_the_dm_list_parses_as_the_channel_list_does(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:test")
    monkeypatch.delenv("TELEGRAM_CHAT_IDS", raising=False)
    monkeypatch.setenv("TELEGRAM_DM_CHAT_IDS", f"me={DM}|warning")
    settings = Settings.from_env()
    (chat,) = settings.telegram_dm_chats
    assert (chat.label, chat.address, chat.min_level) == ("me", DM, Level.WARNING)
    assert settings.telegram_ready, "a DM alone is a destination"
    assert settings.channels("telegram") == (chat,)
    assert settings.channels("telegram", signal=True) == ()
