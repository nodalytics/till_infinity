"""`room` with A and A2 firing on one coin in one hour, on the live paths that wait on timers.

Both shapes can close on the same bar: a coin back at its floor after a pump can also break
a tight week's high. Each shape's book wait, post wait and instrument wait were one-shot
alerts named by coin and hour, and the clock refuses a second alert of the same name: the
scan raised at the second shape, the guard contained it, and every shape after it in that
hour went unscanned. The waits are per coin, so each holds a list under one alert.
"""

from __future__ import annotations

from _room_kit import BTC, coin
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import MessageBus, TestClock
from nautilus_trader.model.identifiers import InstrumentId, TraderId
from nautilus_trader.portfolio.portfolio import Portfolio
from test_room_restart import CLOSE, MIN, SHAPED, Sweep, deliver, gauges, venue_for

from till_infinity.strategies import _book
from till_infinity.strategies import _signal as sig
from till_infinity.strategies.room import room as room_module
from till_infinity.strategies.room.room import Room, RoomConfig

ID = f"{SHAPED}.BINANCE"


class Live:
    """A room on a test clock that takes the live branches: book, post and instrument waits."""

    def __init__(self, monkeypatch, *, both: bool = True, listed: bool = True) -> None:
        if both:
            real = room_module.shapes
            monkeypatch.setattr(
                room_module, "shapes", lambda *a: ["A", "A2"] if "A" in real(*a) else []
            )
        monkeypatch.setattr(_book, "live", lambda _clock: True)
        monkeypatch.setattr(room_module, "LiveClock", TestClock)
        self.snapshots: list[str] = []
        self.requested: list[str] = []
        monkeypatch.setattr(
            Room,
            "request_order_book_snapshot",
            lambda _s, iid, **_k: self.snapshots.append(str(iid)),
        )
        monkeypatch.setattr(Room, "request_instrument", lambda _s, iid: self.requested.append(iid))
        self.posted: list[dict] = []
        self.refused: list[dict] = []
        monkeypatch.setattr(sig, "publish", lambda _s, p: self.posted.append(p))
        monkeypatch.setattr(room_module, "refusal", lambda _s, **k: self.refused.append(k))
        cache = Cache(database=None)
        cache.add_instrument(BTC)
        if listed:
            cache.add_instrument(coin(SHAPED))
        self.clock = TestClock()
        self.clock.set_time((CLOSE + 2 * MIN) * 1_000_000)
        msgbus = MessageBus(trader_id=TraderId("TEST-001"), clock=self.clock)
        portfolio = Portfolio(msgbus=msgbus, cache=cache, clock=self.clock)
        self.room = Room(RoomConfig(instrument_id=BTC.id, host_gauges=False))
        sweep = Sweep(venue_for(), monkeypatch)
        self.room.sweep = sweep  # type: ignore[assignment]
        self.room.register(TraderId("TEST-001"), portfolio, msgbus, cache, self.clock)
        self.room.start()
        gauges(self.room, self.clock, CLOSE + 3 * MIN)
        deliver(self.room, self.clock, sweep.read(CLOSE + 3 * MIN), CLOSE + 4 * MIN)

    def answer(self) -> None:
        """A healthy book for the coin's signal, which the buys now wait for."""
        from test_strategy_book import snapshot

        price = float(self.room._pending[ID][0]["price"])
        self.room._on_book(snapshot(self.room.cache.instrument(InstrumentId.from_str(ID)), price))

    def wait(self, minutes: int = 5) -> None:
        for event in self.clock.advance_time((CLOSE + (4 + minutes) * MIN) * 1_000_000):
            event.handle()

    def signals(self) -> list[tuple[str, str]]:
        return [(r["shape"], r["why"]) for r in self.refused if "shape" in r]


class TestTwoShapesOneHour:
    def test_both_shapes_are_recorded_posted_and_the_hour_settles(self, monkeypatch) -> None:
        """Without the fix the second shape's book alert raised: the hour never settled, A's
        record was overwritten by A2's and A2's post never existed."""
        live = Live(monkeypatch)
        assert live.room.scanned == CLOSE
        assert "2 shapes, 2 taken" in live.room.last_scan
        assert live.snapshots == [ID], "one snapshot answers both shapes"
        live.answer()
        live.wait()
        assert live.signals() == [("A", "signal"), ("A2", "signal")]
        assert len(live.posted) == 2, "A's entry and A2's 'already managing it'"
        assert [r["why"] for r in live.refused if r.get("signal") == "A2"] == [
            "already managing it"
        ]

    def test_the_control_one_shape_waits_for_its_book_and_posts_once(self, monkeypatch) -> None:
        """The live branch is reached: the post is held for the book, then released."""
        live = Live(monkeypatch, both=False)
        assert live.room.scanned == CLOSE
        assert f"room-book-{ID}-{CLOSE // 3_600_000}" in live.clock.timer_names
        assert live.posted == [], "held for the book"
        live.wait()
        assert live.signals() == [("A", "signal")]
        assert len(live.posted) == 1

    def test_a_book_answering_releases_both_posts_at_once(self, monkeypatch) -> None:
        """The snapshot arriving reads both records and both held posts, before any timer."""
        from nautilus_trader.model.data import OrderBookDeltas
        from nautilus_trader.test_kit.stubs.data import TestDataStubs

        live = Live(monkeypatch)
        deltas = TestDataStubs.order_book_snapshot(instrument=coin(SHAPED))
        assert isinstance(deltas, OrderBookDeltas)
        live.room._on_book(deltas)
        assert live.signals() == [("A", "signal"), ("A2", "signal")]
        assert len(live.posted) == 2


class TestInstrumentWait:
    def test_both_shapes_wait_for_an_unlisted_coin_and_both_are_refused(self, monkeypatch) -> None:
        """The instrument is asked for once; when it never comes, each shape says so."""
        live = Live(monkeypatch, listed=False)
        assert live.room.scanned == CLOSE
        assert [str(i) for i in live.requested] == [ID]
        live.wait(2)
        assert [(r["signal"], r["why"]) for r in live.refused if "signal" in r] == [
            ("A", "no instrument"),
            ("A2", "no instrument"),
        ]

    def test_an_instrument_arriving_places_both_in_order(self, monkeypatch) -> None:
        """On arrival A buys and A2 finds the coin already managed, as when it is listed."""
        live = Live(monkeypatch, listed=False)
        live.room.cache.add_instrument(coin(SHAPED))
        live.room.on_instrument(coin(SHAPED))
        live.answer()
        live.wait(2)
        assert [(r["signal"], r["why"]) for r in live.refused if "signal" in r] == [
            ("A2", "already managing it")
        ]
        assert len(live.posted) == 2
