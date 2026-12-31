"""`room` scans every closed hour once, on that hour's bars, whenever the node restarts.

The timeline is production's: the gauges publish a minute after start, the sweep reads
the bars of the hours closed when it *began*, and publishes on a later tick. A sweep
begun at :56 publishes in the next hour with bars one hour short; that scan read every
coin as stale, logged "0 shapes" and moved on, so a rule A shape closing on the hour
was not seen until a second sweep, refetching 2,000 hours a coin, ended eight minutes on.
"""

from __future__ import annotations

from datetime import UTC, datetime

from _room_kit import BTC, quiet_base
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import MessageBus, TestClock
from nautilus_trader.model.identifiers import TraderId
from nautilus_trader.portfolio.portfolio import Portfolio

from till_infinity.risk.room import actors, market
from till_infinity.strategies.room import _history
from till_infinity.strategies.room._calls import Trade
from till_infinity.strategies.room._perps import ShortTrade
from till_infinity.strategies.room.room import Room, RoomConfig, _Coin

H = market.HOUR_MS
MIN = 60_000
#: The hour the shape closes on: 2026-12-26 19:00 UTC.
CLOSE = int(datetime(2026, 12, 26, 19, tzinfo=UTC).timestamp() * 1000)
SHAPED, FLAT = "API3USDT", "FLATUSDT"


def series(last_open: int, after: int = 0) -> dict[int, tuple]:
    """Rule A's quiet base breaking out on the bar opening `last_open`, then `after` flat hours."""
    rows = quiet_base() + [(1.055, 1.06, 1.05, 1.055, 20_000.0)] * after
    first = last_open - (len(rows) - 1 - after) * H
    return {first + k * H: r for k, r in enumerate(rows)}


def flat(last_open: int) -> dict[int, tuple]:
    return {last_open - k * H: (1.0, 1.001, 0.999, 1.0, 20_000.0) for k in range(2100)}


class Venue:
    """Binance's klines endpoint over fixed series: open, high, low, close, ..., quote volume."""

    def __init__(self, coins: dict[str, dict[int, tuple]], down: tuple[str, ...] = ()) -> None:
        self.coins, self.down, self.asked = coins, down, 0

    def get(self, path: str):
        q = dict(kv.split("=") for kv in path.split("?")[1].split("&"))
        if q["symbol"] in self.down:
            raise OSError("refused")
        self.asked += 1
        start, end, limit = int(q["startTime"]), int(q["endTime"]), int(q["limit"])
        rows = self.coins[q["symbol"]]
        opens = [t for t in sorted(rows) if start <= t <= end][:limit]
        return [[t, *rows[t][:4], 0, 0, rows[t][4]] for t in opens]


class Sweep:
    """The real `BarSweep.read` behind a `want` that only records, so the test sets the clock."""

    def __init__(self, venue: Venue, monkeypatch) -> None:
        monkeypatch.setattr(actors, "PACE", 0.0)
        monkeypatch.setattr(actors, "BACKOFF", (0.0, 0.0, 0.0))
        self.real = actors.BarSweep(actors.GaugeConfig(), history=2000)
        self.real._get = venue.get
        self.wanted: dict[str, int] = {}

    def want(self, wanted: dict[str, int], now_ms: int) -> None:
        self.wanted = dict(wanted)

    def read(self, now_ms: int) -> dict:
        self.real.wanted = dict(self.wanted)
        return self.real.read(now_ms)


class Node:
    """One cache, as Redis keeps it across restarts, and a room started on it at `at`."""

    def __init__(self, venue: Venue, monkeypatch, cache: Cache | None = None) -> None:
        self.venue, self.monkeypatch = venue, monkeypatch
        self.cache = cache or Cache(database=None)
        if self.cache.instrument(BTC.id) is None:
            self.cache.add_instrument(BTC)

    def start(self, at: int, scanned: int | None = None, **cfg) -> tuple[Room, Sweep, TestClock]:
        clock = TestClock()
        clock.set_time(at * 1_000_000)
        msgbus = MessageBus(trader_id=TraderId("TEST-001"), clock=clock)
        portfolio = Portfolio(msgbus=msgbus, cache=self.cache, clock=clock)
        # A size cap under the fixture's 0.96M a day keeps every shape from buying: these tests
        # are about which hours are scanned, not about orders.
        room = Room(RoomConfig(instrument_id=BTC.id, host_gauges=False, size_cap=1e5, **cfg))
        sweep = Sweep(self.venue, self.monkeypatch)
        room.sweep = sweep  # type: ignore[assignment]
        room.register(TraderId("TEST-001"), portfolio, msgbus, self.cache, clock)
        if scanned is not None:
            self.cache.add(room._key("scanned"), str(scanned).encode())
        room.start()
        return room, sweep, clock


def gauges(room: Room, clock: TestClock, at: int, *, btc: bool = True) -> None:
    clock.set_time(at * 1_000_000)
    sent = {
        actors.UNIVERSE: {"symbols": [SHAPED, FLAT]},
        actors.MOOD: {"mood": 0.5},
        actors.FLUSH: {"on": False},
        **({actors.BTC: {"d30": 0.05, "d7": 0.01}} if btc else {}),
    }
    for topic, payload in sent.items():
        room.msgbus.publish(topic=topic, msg={**payload, "at": at})


def deliver(room: Room, clock: TestClock, payload: dict, at: int) -> None:
    clock.set_time(at * 1_000_000)
    room.msgbus.publish(topic=actors.BARS, msg={**payload, "at": at})


def found(room: Room) -> list[tuple[str, str, int]]:
    return [(s["symbol"], s["shape"], s["hour"] * H) for s in room.signals]


def venue_for(close: int = CLOSE, after: int = 0) -> Venue:
    return Venue({SHAPED: series(close - H, after), FLAT: flat(close - H + after * H)})


class TestRestartBeforeTheClose:
    def test_a_sweep_begun_at_55_ends_short_and_the_hour_waits_for_its_bars(
        self, monkeypatch
    ) -> None:
        """Production on the day: started 18:55, the first sweep read at 18:56 and published at
        19:04 with bars to 18:00. The hour waits, a sweep is asked from where each coin now ends
        (one hour, not 2,000), and its bars scan the hour once with the shape in it."""
        venue = venue_for()
        room, sweep, clock = Node(venue, monkeypatch).start(CLOSE - 5 * MIN + 20_000)
        gauges(room, clock, CLOSE - 4 * MIN + 20_000)
        assert sweep.wanted == {SHAPED: 0, FLAT: 0}
        short = sweep.read(CLOSE - 4 * MIN + 20_000)
        assert short["hour"] == CLOSE - 2 * H, "the sweep began before 19:00"
        gauges(room, clock, CLOSE + 2 * MIN + 20_000)
        deliver(room, clock, short, CLOSE + 4 * MIN + 20_000)
        assert room.scanned != CLOSE
        assert found(room) == []
        assert sweep.wanted == {SHAPED: CLOSE - 2 * H, FLAT: CLOSE - 2 * H}
        asked = venue.asked
        deliver(room, clock, sweep.read(CLOSE + 4 * MIN + 20_000), CLOSE + 5 * MIN + 20_000)
        assert venue.asked - asked == 2, "one request a coin for the hour it lacked"
        assert found(room) == [(SHAPED, "A", CLOSE)]
        assert room.scanned == CLOSE
        assert room.last_scan.startswith("room: 2 coins, 2 ready, 0 stale/missing, 1 shapes")

    def test_the_control_a_sweep_begun_after_the_close_scans_at_once(self, monkeypatch) -> None:
        """Started at 19:02: the first sweep already covers the 18:00 bar, so it scans."""
        room, sweep, clock = Node(venue_for(), monkeypatch).start(CLOSE + 2 * MIN)
        gauges(room, clock, CLOSE + 3 * MIN)
        deliver(room, clock, sweep.read(CLOSE + 3 * MIN), CLOSE + 11 * MIN)
        assert found(room) == [(SHAPED, "A", CLOSE)]
        assert room.scanned == CLOSE


class TestGaugesFirst:
    def test_bars_before_the_btc_reading_wait_for_it_rather_than_skip_the_hour(
        self, monkeypatch
    ) -> None:
        """A warm start can have the bars in before the BTC gauge's first read; the hour then
        waits for it inside the hour, where it was skipped as `btc_unmeasured`."""
        room, sweep, clock = Node(venue_for(), monkeypatch).start(CLOSE + 2 * MIN)
        gauges(room, clock, CLOSE + 3 * MIN, btc=False)
        deliver(room, clock, sweep.read(CLOSE + 3 * MIN), CLOSE + 3 * MIN)
        assert room.scanned is None
        assert found(room) == []
        clock.set_time((CLOSE + 4 * MIN) * 1_000_000)
        room.msgbus.publish(topic=actors.BTC, msg={"d30": 0.05, "d7": 0.01, "at": CLOSE + 4 * MIN})
        assert found(room) == [(SHAPED, "A", CLOSE)]


class TestFailedCoins:
    def test_a_coin_still_failing_after_the_retries_is_scanned_without_and_named(
        self, monkeypatch
    ) -> None:
        """The sweep has retried it; the hour is scanned on the rest and the log names it."""
        venue = venue_for()
        venue.down = (FLAT,)
        room, sweep, clock = Node(venue, monkeypatch).start(CLOSE + 2 * MIN)
        gauges(room, clock, CLOSE + 3 * MIN)
        payload = sweep.read(CLOSE + 3 * MIN)
        assert payload["failed"] == [FLAT]
        deliver(room, clock, payload, CLOSE + 4 * MIN)
        assert found(room) == [(SHAPED, "A", CLOSE)]
        assert room.last_scan.startswith("room: 2 coins, 1 ready, 1 stale/missing, 1 shapes")


class TestCatchUp:
    def test_a_restart_spanning_two_closes_scans_both_oldest_first(self, monkeypatch) -> None:
        """Last scanned 18:00, down until 20:02: 19:00 and 20:00 are each scanned on the bars up
        to them, and the shape is found on the 19:00 hour it closed on."""
        node = Node(venue_for(after=1), monkeypatch)
        room, sweep, clock = node.start(CLOSE + H + 2 * MIN, scanned=CLOSE - H)
        assert room.scanned == CLOSE - H
        gauges(room, clock, CLOSE + H + 3 * MIN)
        deliver(room, clock, sweep.read(CLOSE + H + 3 * MIN), CLOSE + H + 4 * MIN)
        assert found(room) == [(SHAPED, "A", CLOSE)]
        assert room.scanned == CLOSE + H
        assert room.last_scan.endswith("(hour 2026-12-26 20:00Z)")

    def test_the_control_an_hour_older_than_the_buys_life_is_not_scanned(self, monkeypatch) -> None:
        """Down for a day and more: the shape's hour is past the 24 h its legs would live."""
        node = Node(venue_for(after=30), monkeypatch)
        room, sweep, clock = node.start(CLOSE + 30 * H + 2 * MIN, scanned=CLOSE - H)
        gauges(room, clock, CLOSE + 30 * H + 3 * MIN)
        deliver(room, clock, sweep.read(CLOSE + 30 * H + 3 * MIN), CLOSE + 30 * H + 4 * MIN)
        assert found(room) == []
        assert room.scanned == CLOSE + 30 * H


class TestDoubleStart:
    def test_a_second_start_on_the_same_cache_does_not_scan_the_hour_again(
        self, monkeypatch
    ) -> None:
        """The settled hour is kept in the cache. The throttle would stop a second call on the
        coin but not a second scan of the hour, which is what this reads."""
        node = Node(venue_for(), monkeypatch)
        first, sweep, clock = node.start(CLOSE + 2 * MIN)
        gauges(first, clock, CLOSE + 3 * MIN)
        payload = sweep.read(CLOSE + 3 * MIN)
        deliver(first, clock, payload, CLOSE + 4 * MIN)
        assert found(first) == [(SHAPED, "A", CLOSE)]
        first.stop()
        again, _, clock = node.start(CLOSE + 6 * MIN)
        gauges(again, clock, CLOSE + 7 * MIN)
        deliver(again, clock, payload, CLOSE + 8 * MIN)
        assert again.last_scan == "", "scanned again; the throttle alone would hide it"
        assert again.scanned == CLOSE

    def test_the_control_a_fresh_cache_scans_it(self, monkeypatch) -> None:
        node = Node(venue_for(), monkeypatch)
        room, sweep, clock = node.start(CLOSE + 6 * MIN)
        gauges(room, clock, CLOSE + 7 * MIN)
        deliver(room, clock, sweep.read(CLOSE + 7 * MIN), CLOSE + 8 * MIN)
        assert found(room) == [(SHAPED, "A", CLOSE)]


class TestWarmStart:
    def test_a_restart_reloads_the_bars_and_asks_only_for_the_hours_since(
        self, monkeypatch
    ) -> None:
        """Saved at the 19:00 scan, restarted at 21:02: two hours a coin, one request each."""
        venue = venue_for(after=2)
        node = Node(venue, monkeypatch)
        first, sweep, clock = node.start(CLOSE + 2 * MIN)
        gauges(first, clock, CLOSE + 3 * MIN)
        deliver(first, clock, sweep.read(CLOSE + 3 * MIN), CLOSE + 4 * MIN)
        kept = {k: list(c.close) for k, c in first.coins.items()}
        first.stop()
        again, sweep, clock = node.start(CLOSE + 2 * H + 2 * MIN)
        assert {k: list(c.close) for k, c in again.coins.items()} == kept
        gauges(again, clock, CLOSE + 2 * H + 3 * MIN)
        assert sweep.wanted == {SHAPED: CLOSE - H, FLAT: CLOSE - H}
        asked = venue.asked
        payload = sweep.read(CLOSE + 2 * H + 3 * MIN)
        assert venue.asked - asked == 2
        assert {s: len(r) for s, r in payload["bars"].items()} == {SHAPED: 2, FLAT: 2}

    def test_the_control_a_cold_cache_asks_for_the_whole_history(self, monkeypatch) -> None:
        room, sweep, clock = Node(venue_for(after=2), monkeypatch).start(CLOSE + 2 * H + 2 * MIN)
        assert room.coins == {}
        gauges(room, clock, CLOSE + 2 * H + 3 * MIN)
        assert sweep.wanted == {SHAPED: 0, FLAT: 0}


def scanned_at(close: int, monkeypatch) -> tuple[Node, Room, TestClock]:
    """A room that has scanned the hour closing at `close`, on the cache a restart reads."""
    node = Node(venue_for(close), monkeypatch)
    room, sweep, clock = node.start(close + 2 * MIN)
    gauges(room, clock, close + 3 * MIN)
    deliver(room, clock, sweep.read(close + 3 * MIN), close + 4 * MIN)
    assert room.scanned == close
    return node, room, clock


def blob(node: Node, room: Room) -> dict[str, list[float]]:
    coins = _history.unpack(node.cache.get(room._key("bars")), _Coin)
    return {key: list(coin.close) for key, coin in coins.items()}


def hold(room: Room, symbol: str) -> str:
    key = str(room._id(symbol))
    room.calls.trades[key] = Trade(
        id=1, instrument=key, source="scanner A", lo=0.99, hi=1.0, stop=0.9, first_stop=0.9,
        target_pct=0.15, added_ms=0, status="open",
    )  # fmt: skip
    return key


def screen(room: Room, clock: TestClock, symbols: list[str]) -> None:
    at = clock.timestamp_ns() // 1_000_000 + MIN
    clock.set_time(at * 1_000_000)
    room.msgbus.publish(topic=actors.UNIVERSE, msg={"symbols": symbols, "at": at})


class TestTheBarBlob:
    """Every coin's 2,000 hours went to Redis after every hourly scan, ~50 MB a write at 620
    coins; the blob only saves a restart its warm-up, so it is written every six hours and
    on stop, holding only the coins a restart will want."""

    def test_an_hourly_scan_writes_the_hour_and_not_the_bars(self, monkeypatch) -> None:
        """19:00 is not a sixth hour: `scanned` is written, which a restart needs to scan each
        hour once, and the 50 MB blob is not."""
        node, room, _ = scanned_at(CLOSE, monkeypatch)
        assert node.cache.get(room._key("scanned")) == str(CLOSE).encode()
        assert node.cache.get(room._key("bars")) is None

    def test_the_control_a_sixth_hour_writes_the_bars(self, monkeypatch) -> None:
        """18:00 is, so the blob a crash falls back on is at most six hours old."""
        node, room, _ = scanned_at(CLOSE - H, monkeypatch)
        assert blob(node, room) == {k: list(c.close) for k, c in room.coins.items()}
        assert set(blob(node, room)) == {str(room._id(SHAPED)), str(room._id(FLAT))}

    def test_a_coin_whose_call_closed_is_dropped_from_the_blob(self, monkeypatch) -> None:
        """FLAT left the screen while bought, so its bars stay in memory; the call then
        closed, and the stop's blob leaves it out rather than carry it until the next screen."""
        node, room, clock = scanned_at(CLOSE, monkeypatch)
        flat_key = hold(room, FLAT)
        screen(room, clock, [SHAPED])
        assert flat_key in room.coins
        del room.calls.trades[flat_key]
        room.stop()
        assert set(blob(node, room)) == {str(room._id(SHAPED))}

    def test_the_control_a_held_coin_off_the_screen_is_kept_and_restored(self, monkeypatch) -> None:
        """Still bought, FLAT stays in the blob, and a restart reloads exactly what was saved."""
        node, room, clock = scanned_at(CLOSE, monkeypatch)
        hold(room, FLAT)
        screen(room, clock, [SHAPED])
        room.stop()
        saved = blob(node, room)
        assert set(saved) == {str(room._id(SHAPED)), str(room._id(FLAT))}
        again, _, _ = node.start(CLOSE + H + 2 * MIN)
        assert {k: list(c.close) for k, c in again.coins.items()} == saved

    def test_a_shorter_history_trims_the_restored_bars_on_save(self, monkeypatch) -> None:
        """FLAT restored at 2,000 bars under `history=50`: appending drops one bar per bar, so
        the oversize arrays would persist; the blob keeps each coin's last 50."""
        node, room, _ = scanned_at(CLOSE, monkeypatch)
        room.stop()
        whole = blob(node, room)
        assert len(whole[str(room._id(FLAT))]) == 2000
        again, _, _ = node.start(CLOSE + 2 * MIN, history=50)
        again.stop()
        assert blob(node, again) == {k: v[-50:] for k, v in whole.items()}

    def test_a_perp_long_keeps_its_perp_in_the_blob_and_the_control_an_unheld_one_goes(
        self, monkeypatch
    ) -> None:
        """Off the perps screen, a perp held long keeps its bars like a short does, so the
        long side's restart has them; the unheld perp beside it is pruned from both."""
        node, room, _ = scanned_at(CLOSE, monkeypatch)
        bars = room.coins[str(room._id(FLAT))]
        room.perp_coins = {"ZKPUSDT": bars, "OLDUSDT": bars}
        room.perp_longs.trades["ZKPUSDT-PERP.BINANCE"] = ShortTrade(
            id=1, instrument="ZKPUSDT-PERP.BINANCE", source="scanner A", lo=0.99, hi=1.0,
            stop=0.9, first_stop=0.9, target_pct=0.15, added_ms=0, status="open",
        )  # fmt: skip
        room._on_perps({"contracts": [], "listed": []})
        room._save_bars(perps=True)
        saved = _history.unpack(node.cache.get(room._key("perp_bars")), _Coin)
        assert set(room.perp_coins) == set(saved) == {"ZKPUSDT"}
