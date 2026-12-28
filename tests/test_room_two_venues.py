"""Two `room` desks on one node, Binance's and Bybit's, each hear only the gauges they host.

The node has one message bus. With bare topics each room took both venues' universes, the
later one standing, and both sweeps' bars: production's rooms each logged "216 coins, 71 ready,
145 stale/missing" for hours, on the same universe, and asked Binance for Bybit-only coins.
"""

from __future__ import annotations

from concurrent.futures import Future

from _room_kit import BTC
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import MessageBus, TestClock
from nautilus_trader.model.identifiers import InstrumentId, TraderId
from nautilus_trader.portfolio.portfolio import Portfolio
from test_room_restart import CLOSE, MIN, Venue, flat

from till_infinity.risk.room import actors
from till_infinity.strategies.room import room as room_module
from till_infinity.strategies.room.room import Room, RoomConfig

BINANCE_ONLY, BOTH, BYBIT_ONLY = "AAAUSDT", "BBBUSDT", "CCCUSDT"
BYBIT_BTC = InstrumentId.from_str("BTCUSDT-SPOT.BYBIT")


class BybitVenue(Venue):
    """Bybit's kline endpoint over the same series: newest first, turnover in column 6."""

    def get(self, path: str):
        q = dict(kv.split("=") for kv in path.split("?")[1].split("&"))
        rows = self.coins[q["symbol"]]
        opens = [t for t in sorted(rows) if int(q["start"]) <= t <= int(q["end"])]
        listed = [[t, *rows[t][:4], 0, rows[t][4]] for t in reversed(opens)]
        return {"retCode": 0, "result": {"list": listed}}


def publish(gauge, payload: dict, at: int) -> None:
    """A finished read through the gauge's own `_tick`, which is what publishes it live."""
    gauge.clock.set_time(at * 1_000_000)
    done: Future = Future()
    done.set_result(payload)
    gauge._running = done
    gauge._tick()


class Node:
    """One bus and cache; rooms started on them host their gauges, which never touch a network."""

    def __init__(self, monkeypatch) -> None:
        monkeypatch.setattr(room_module, "LiveClock", TestClock)
        monkeypatch.setattr(actors._Polled, "on_start", lambda self: None)
        monkeypatch.setattr(actors, "PACE", 0.0)
        self.clock = TestClock()
        self.clock.set_time((CLOSE + MIN) * 1_000_000)
        self.msgbus = MessageBus(trader_id=TraderId("TEST-001"), clock=self.clock)
        self.cache = Cache(database=None)
        self.cache.add_instrument(BTC)
        self.portfolio = Portfolio(msgbus=self.msgbus, cache=self.cache, clock=self.clock)

    def start(self, anchor: InstrumentId, tag: str, venue: Venue) -> Room:
        room = Room(RoomConfig(instrument_id=anchor, order_id_tag=tag, size_cap=1e5))
        room.register(TraderId("TEST-001"), self.portfolio, self.msgbus, self.cache, self.clock)
        room.start()
        assert room.sweep is not None, "the room hosts its own sweep"
        room.sweep._get = venue.get
        return room


def screen(room: Room, symbols: list[str], at: int) -> None:
    hosted = {g.topic: g for g in room._hosted}
    publish(hosted[actors.UNIVERSE], {"symbols": symbols}, at)
    publish(hosted[actors.MOOD], {"mood": 0.5}, at)
    publish(hosted[actors.FLUSH], {"on": False}, at)
    publish(hosted[actors.BTC], {"d30": 0.05, "d7": 0.01}, at)


def sweep(room: Room, at: int) -> None:
    assert room.sweep is not None
    publish(room.sweep, room.sweep.read(at), at)


def binance() -> Venue:
    return Venue({s: flat(CLOSE - 60 * MIN) for s in (BINANCE_ONLY, BOTH)})


def bybit() -> BybitVenue:
    return BybitVenue({s: flat(CLOSE - 60 * MIN) for s in (BOTH, BYBIT_ONLY)})


def test_two_rooms_each_scan_their_own_universe_on_their_own_bars(monkeypatch) -> None:
    """Without the scope the Bybit screen, published second, replaced Binance's in both rooms:
    Binance's sweep asked for the coin Binance does not list, its failed read settled the hour
    in the Bybit room too, and each scanned one of two coins."""
    node = Node(monkeypatch)
    spot = node.start(BTC.id, "ROM_1h_BINANCE", binance())
    other = node.start(BYBIT_BTC, "ROM_1h_BYBIT", bybit())
    screen(spot, [BINANCE_ONLY, BOTH], CLOSE + MIN)
    screen(other, [BOTH, BYBIT_ONLY], CLOSE + MIN + 1_000)
    sweep(spot, CLOSE + 2 * MIN)
    sweep(other, CLOSE + 3 * MIN)
    for room in (spot, other):
        assert room.scanned == CLOSE
        assert room.last_scan.startswith("room: 2 coins, 2 ready, 0 stale/missing"), room.last_scan
    assert spot.screened == [BINANCE_ONLY, BOTH]
    assert other.screened == [BOTH, BYBIT_ONLY]
    assert set(spot.coins) == {f"{BINANCE_ONLY}.BINANCE", f"{BOTH}.BINANCE"}
    assert set(other.coins) == {f"{BOTH}-SPOT.BYBIT", f"{BYBIT_ONLY}-SPOT.BYBIT"}


def test_the_control_one_room_alone_scans_every_coin(monkeypatch) -> None:
    """The same fixture with one room on the bus: the series cover the closed hour, so a
    shortfall above is the other room's, not the fixture's."""
    node = Node(monkeypatch)
    spot = node.start(BTC.id, "ROM_1h_BINANCE", binance())
    screen(spot, [BINANCE_ONLY, BOTH], CLOSE + MIN)
    sweep(spot, CLOSE + 2 * MIN)
    assert spot.last_scan.startswith("room: 2 coins, 2 ready, 0 stale/missing")
