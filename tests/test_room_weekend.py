"""`room`'s weekend rest, through the real scan: a long whose signal hour closes on a UTC
Saturday or Sunday is declined as `weekend_rest` when the switch is on, and bought but
counted as `weekend_would_rest` when it is off, so the forward read has its control.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from _room_kit import BTC, H_NS, GaugeReplay, GaugeReplayConfig, bars, calm, coin, engine
from _room_kit import quiet_base as base
from nautilus_trader.model.enums import OrderSide

from till_infinity.strategies.room.room import Room, RoomConfig, shapes
from till_infinity.utils import topics

ZKP = coin("ZKPUSDT")
ROWS = base() + [(1.055, 1.06, 1.05, 1.055, 20_000.0)] * 3


def _first_signal_row() -> int:
    cols = [[r[j] for r in ROWS] for j in (1, 2, 3, 4)]
    return next(k for k in range(len(ROWS)) if shapes(*(c[: k + 1] for c in cols)))


FIRES = _first_signal_row()


class Noting(Room):
    """`room` keeping the notes it publishes, which is where a refusal is recorded."""

    def on_start(self) -> None:
        self.notes: list[dict] = []
        self.msgbus.subscribe(topic=topics.NOTES, handler=self.notes.append)
        super().on_start()


def scan(closes: str, **cfg):
    """The scan over a base whose breakout hour closes at `closes`, an ISO UTC time."""
    at = int(datetime.fromisoformat(closes).replace(tzinfo=UTC).timestamp()) * 10**9
    start = at - (FIRES + 1) * H_NS
    e = engine([BTC, ZKP])
    b, q = bars(ZKP, ROWS, start=start)
    e.add_data(b)
    e.add_data(q)
    e.add_actor(
        GaugeReplay(
            GaugeReplayConfig(every_hour=calm(["ZKPUSDT"]), hours=len(ROWS), start_ns=start)
        )
    )
    room = Noting(
        RoomConfig(
            instrument_id=BTC.id, host_gauges=False, manage_step="1-HOUR", sell_haircut=0.0,
            track=("ZKPUSDT",), **cfg,
        )
    )  # fmt: skip
    e.add_strategy(room)
    e.run()
    return e, room


def buys(e) -> list:
    return [o for o in e.cache.orders(instrument_id=ZKP.id) if o.side == OrderSide.BUY]


def rests(room) -> list[dict]:
    return [n for n in room.notes if n["rationale"] == "weekend_rest"]


@pytest.fixture(autouse=True)
def _unset(monkeypatch) -> None:
    monkeypatch.delenv("TRADING_ROOM_WEEKEND_REST", raising=False)


class TestOn:
    def test_a_saturday_signal_is_declined_and_counted(self) -> None:
        e, room = scan("2026-02-07T16:00", weekend_rest=True)
        (signal,) = room.signals
        assert signal["hour"] * 3_600_000 == int(
            datetime(2026, 2, 7, 16, tzinfo=UTC).timestamp() * 1000
        )
        assert (signal["taken"], signal["rest"], signal["weekend"]) == (
            False, "weekend_rest", "Saturday",
        )  # fmt: skip
        assert room.counts == {"weekend_rest": 1}
        assert len(rests(room)) == 1
        assert buys(e) == []

    def test_the_control_a_monday_signal_is_bought(self) -> None:
        e, room = scan("2026-02-09T16:00", weekend_rest=True)
        assert [(s["taken"], "rest" in s) for s in room.signals] == [(True, False)]
        assert room.counts == {}
        assert buys(e)

    def test_the_environment_turns_it_on(self, monkeypatch) -> None:
        monkeypatch.setenv("TRADING_ROOM_WEEKEND_REST", "1")
        e, room = scan("2026-02-08T10:00")
        assert room.counts == {"weekend_rest": 1}
        assert buys(e) == []


class TestOff:
    def test_a_saturday_signal_is_bought_and_counted_as_would_rest(self) -> None:
        """The forward control: the long is taken and the count says it would have rested."""
        e, room = scan("2026-02-07T16:00")
        (signal,) = room.signals
        assert (signal["taken"], signal["weekend"], "rest" in signal) == (True, "Saturday", False)
        assert room.counts == {"weekend_would_rest": 1}
        assert rests(room) == []
        assert buys(e)


class TestBoundary:
    """The day is the signal bar's close in UTC: the bar closing Sunday 23:00 is a weekend
    hour, the one closing Monday 00:00 is not."""

    def test_sunday_2300_rests(self) -> None:
        e, room = scan("2026-02-08T23:00", weekend_rest=True)
        assert room.counts == {"weekend_rest": 1}
        assert buys(e) == []

    def test_monday_0000_is_bought(self) -> None:
        e, room = scan("2026-02-09T00:00", weekend_rest=True)
        assert room.counts == {}
        assert [s["taken"] for s in room.signals] == [True]
        assert buys(e)
