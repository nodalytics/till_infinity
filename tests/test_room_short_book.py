"""room's perp trades and the order book: the depth cap against the perp's bids for a short and
its asks for a long, the fault rest on a missing or stale perp book, and the in-trade exits.

Without these a short sized against spot's book, or against the asks, reads the same in the
journal as one sized correctly: the spot book here is always healthy and never consulted.
"""

from __future__ import annotations

from collections import deque
from datetime import timedelta
from types import SimpleNamespace

import pytest
import test_room_venue
from _room_kit import GaugeReplay, GaugeReplayConfig, bars, calm, coin
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.enums import AccountType, OmsType, OrderSide, OrderType
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.objects import Money
from test_book_guard import _fake, _mode
from test_room_short_orders import CONTRACT, ZKP, path, perp
from test_room_venue import SPOT_ZKP, LongProbe, _buys, run_long
from test_strategy_book import ASKS, BIDS, heavy, snapshot
from test_trade_signals import Catcher, text

from till_infinity.risk import bookguard
from till_infinity.risk.bookguard import Exits
from till_infinity.strategies import _book
from till_infinity.strategies.room import _book_exits
from till_infinity.strategies.room._calls import Call
from till_infinity.strategies.room._perps import short_zone
from till_infinity.strategies.room.room import Room, RoomConfig

X = Exits()
HOUR = 7
#: A deep, tight spot book for the same coin, left beside the signal where `_book_for` finds it.
SPOT = "ZKPUSDT.BYBIT"
SPOT_BOOK = _book.book_view(heavy(BIDS), heavy(ASKS), 1.0)
#: Bids with a wall at -0.5%, 5x the median near bid: what a short's take-half exit reads.
WALL_BIDS = [(0.999, 1000.0), (0.995, 5000.0), (0.985, 1000.0), (0.96, 5000.0)]


class BookProbe(Room):
    """`room` selling one short through `_on_perp_book` on the perp's bar `at`, as the scan does."""

    def __init__(self, config: RoomConfig, at: int = 2) -> None:
        super().__init__(config)
        self.at, self.seen, self.why = at, 0, None

    def on_start(self) -> None:
        super().on_start()
        self.subscribe_bars(self._hourly(ZKP.id))

    def on_bar(self, bar) -> None:
        super().on_bar(bar)
        if bar.bar_type.instrument_id != ZKP.id:
            return
        self.seen += 1
        if self.seen != self.at:
            return
        px = float(bar.close)
        call = Call(ZKP.id, *short_zone(px), 0.15, "scanner A2-fail", 0.5, HOUR)
        self._books[SPOT] = (HOUR, SPOT_BOOK | {"book_at": self.clock.timestamp()})

        def done(why: str) -> None:
            self.why = why
            self._sold(call, "A2-fail", 2, {"symbol": "ZKPUSDT"}, why)

        self._on_perp_book(self.shorts, call, px, CONTRACT, 2, done)


def answering(monkeypatch, delay: float | None, bids=BIDS, asks=ASKS, age: float = 0.0) -> list:
    """The venue answers every snapshot `delay` s on, its reading `age` s old; None never."""
    monkeypatch.setattr(_book, "live", lambda _clock: True)
    asked: list[str] = []
    read = _book.read

    def aged(strategy, deltas, price=None):
        got = read(strategy, deltas, price)
        return got | {"book_at": got["book_at"] - age} if got else got

    monkeypatch.setattr(_book, "read", aged)

    def request(self, iid, limit=None, **_kw) -> None:
        asked.append(str(iid))
        if delay is None:
            return
        deltas = snapshot(self.cache.instrument(iid), 1.0, bids, asks)
        self.clock.set_time_alert(
            name=f"answer-{iid}-{len(asked)}",
            alert_time=self.clock.utc_now() + timedelta(seconds=delay),
            callback=lambda _event: self.on_historical_data(deltas),
        )

    monkeypatch.setattr(Room, "request_order_book_snapshot", request)
    return asked


def run(hours: int = 6):
    e = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    e.add_venue(
        venue=Venue("BYBIT"),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=None,
        starting_balances=[Money(10_000.0, USDT)],
    )
    anchor = coin("BTCUSDT", "BYBIT")
    for i in (anchor, perp("BTCUSDT"), ZKP):
        e.add_instrument(i)
    b, q = bars(ZKP, path([1.0] * hours))
    e.add_data(b)
    e.add_data(q)
    e.add_actor(GaugeReplay(GaugeReplayConfig(every_hour=calm([]), hours=hours)))
    catcher = Catcher()
    e.add_actor(catcher)
    config = RoomConfig(instrument_id=anchor.id, host_gauges=False, manage_step="1-HOUR")
    probe = BookProbe(config)
    e.add_strategy(probe)
    e.run()
    return e, probe, catcher.got


def entries(e, kind=OrderType.LIMIT) -> list:
    return [
        o
        for o in e.cache.orders(instrument_id=ZKP.id)
        if o.side == OrderSide.SELL and o.order_type == kind
    ]


def notional(orders) -> float:
    return sum(float(o.price) * float(o.quantity) for o in orders)


def book_counts(probe) -> dict:
    return {k: v for k, v in probe.counts.items() if k.startswith("book_") and "exit" not in k}


class TestEntry:
    def test_control_a_healthy_perp_book_sells_the_short_whole(self, monkeypatch) -> None:
        """Every snapshot asked for is the perp's; none is the spot coin's."""
        asked = answering(monkeypatch, 1.0)
        e, p, got = run()
        assert p.why == ""
        assert len(entries(e)) == 2
        assert book_counts(p) == {}
        assert asked
        assert set(asked) == {str(ZKP.id)}
        assert "capped" not in text(got[0])

    def test_thin_bids_cut_the_short_to_the_cap_and_the_alert_says_so(self, monkeypatch) -> None:
        answering(monkeypatch, 1.0)
        e, _, _ = run()
        meant = notional(entries(e))
        thin = [(f, q * 0.6 * meant / (0.15 * _book.book_view(BIDS, ASKS, 1.0)["bid_usd2"]))
                for f, q in BIDS]  # fmt: skip
        answering(monkeypatch, 1.0, bids=thin)
        e, p, got = run()
        sells = entries(e)
        assert notional(sells) == pytest.approx(0.6 * meant, rel=0.05)
        assert book_counts(p) == {"book_capped": 1}
        assert any("book_cap=0.6" in t for o in sells for t in o.tags)
        assert "Size       50% of normal · capped to book depth (60%)" in text(got[0]).splitlines()

    def test_control_thin_asks_do_not_cut_a_short(self, monkeypatch) -> None:
        """The same thinning on the asks changes nothing: a short's cap reads the bids."""
        answering(monkeypatch, 1.0)
        e, _, _ = run()
        whole = [(o.price, o.quantity) for o in entries(e)]
        answering(monkeypatch, 1.0, asks=[(f, q * 0.01) for f, q in ASKS])
        e, p, _ = run()
        assert [(o.price, o.quantity) for o in entries(e)] == whole
        assert book_counts(p) == {}

    def test_bids_too_thin_for_the_minimum_fill_sell_nothing(self, monkeypatch) -> None:
        answering(monkeypatch, 1.0, bids=[(f, q * 0.001) for f, q in BIDS])
        e, p, _ = run()
        assert p.why.startswith("book: book_thin")
        assert not entries(e)
        assert book_counts(p) == {"book_thin": 1}

    def test_no_perp_book_sells_nothing_though_spot_s_is_healthy(self, monkeypatch) -> None:
        answering(monkeypatch, None)
        e, p, _ = run()
        assert p.why.startswith("book: book_absent")
        assert not entries(e)
        assert book_counts(p) == {"book_absent": 1}

    def test_a_stale_perp_book_sells_nothing_though_spot_s_is_fresh(self, monkeypatch) -> None:
        answering(monkeypatch, 1.0, age=31.0)
        e, p, _ = run()
        assert p.why.startswith("book: book_stale")
        assert not entries(e)
        assert book_counts(p) == {"book_stale": 1}

    def test_a_resting_short_pays_no_spread_and_a_market_one_would(self, monkeypatch) -> None:
        """The shorts rest sell limits in the zone, as the longs rest buys: a 120 bp perp book
        still sells. The same reading on a market-style short with a 5% stop is refused on it."""
        wide = [(f * 0.988, q) for f, q in BIDS]
        answering(monkeypatch, 1.0, bids=wide)
        e, p, _ = run()
        assert p.why == ""
        assert entries(e)
        reading = _book.book_view(wide, ASKS, 1.0) | {"book_at": 1_000.0}
        assert reading["spread_bps"] > 100
        s, instrument = _fake(), SimpleNamespace(min_notional=None, id=ZKP.id)
        monkeypatch.setattr(_book._spot, "usd_per", lambda _s, _i: 1.0)
        got = _book.guard(s, "room", reading, instrument, side=-1, notional=25.0,
                          stop_fraction=0.05, style="market")  # fmt: skip
        assert got.reason == "book_spread"


# ---- in the trade: the mirrored exits, shadow by default ----


class TestMirroredReadings:
    def test_a_bid_wall_below_and_short_of_take_half_fires_for_a_short(self) -> None:
        reading = _book.book_view(WALL_BIDS, ASKS, 1.0) | {"book_mid": 1.0}
        assert bookguard.wall_ahead(reading, 0.90, X, side=-1).startswith("bid wall")
        assert not bookguard.wall_ahead(reading, 0.997, X, side=-1)
        assert not bookguard.wall_ahead(_book.book_view(BIDS, ASKS, 1.0) | {"book_mid": 1.0},
                                        0.90, X, side=-1)  # fmt: skip

    def test_a_short_s_stack_is_the_asks(self) -> None:
        asks, bids = {"imb1": 0.30}, {"imb1": 0.70}
        assert bookguard.stacking(deque([asks] * 3), X, side=-1)
        assert not bookguard.stacking(deque([bids] * 3), X, side=-1)

    def test_a_short_s_held_stop_rises_but_never_past_the_first(self) -> None:
        assert bookguard.held_stop(1.00, 1.07, 0.995, X, side=-1) == pytest.approx(1.02)
        assert bookguard.held_stop(1.06, 1.07, 1.059, X, side=-1) == 1.07
        assert bookguard.held_stop(1.07, 1.07, 1.069, X, side=-1) is None
        assert bookguard.held_stop(1.00, 1.07, 0.90, X, side=-1) is None


class _Shorts:
    def __init__(self, trade) -> None:
        self.trades = {"ZKPUSDT-LINEAR.BYBIT": trade}
        self.rules = SimpleNamespace(partial=0.5, partial_at=0.10)
        self.did: list[tuple] = []

    def partial_now(self, trade, px) -> bool:
        self.did.append(("half", px))
        return True

    def hold(self, trade, want, until) -> None:
        self.did.append(("hold", round(want, 6)))

    def now_ms(self) -> int:
        return 0


def _short_room(monkeypatch, mode: str, **trade):
    _mode(monkeypatch, mode)
    posts: list[str] = []
    monkeypatch.setattr(_book_exits, "_post", lambda _r, _k, _v, words, _s: posts.append(words))
    t = SimpleNamespace(id=1, status="open", closing="", entry=1.0, partial_done=False,
                        trailing=False, stop=1.07, first_stop=1.07)  # fmt: skip
    t.__dict__.update(trade)
    room = _fake(shorts=_Shorts(t), snapshots=None)
    return room, _book_exits.watch(room, "shorts"), posts


KEY = "ZKPUSDT-LINEAR.BYBIT"
BID_WALL = _book.book_view(WALL_BIDS, ASKS, 1.0) | {"book_at": 999.0, "book_mid": 1.0}
ASKS_STACK = {"imb1": 0.3, "book_at": 999.0, "book_mid": 0.995}


class TestShortExits:
    def test_shadow_counts_the_early_cover_and_places_nothing(self, monkeypatch) -> None:
        room, w, posts = _short_room(monkeypatch, "shadow")
        w._got(KEY, "1", BID_WALL)
        assert room.counts == {"book_exit_would_take_half": 1}
        assert (room.shorts.did, posts) == ([], [])

    def test_on_covers_half_at_a_bid_wall_and_says_why(self, monkeypatch) -> None:
        room, w, posts = _short_room(monkeypatch, "on")
        w._got(KEY, "1", BID_WALL)
        assert room.shorts.did == [("half", 1.0)]
        assert posts == ["closed: buy wall ahead"]

    def test_control_an_ask_wall_is_not_a_short_s_wall(self, monkeypatch) -> None:
        ask_wall = _book.book_view(BIDS, [(1.005, 5000.0), *ASKS], 1.0)
        assert bookguard.wall_ahead(ask_wall | {"book_mid": 1.0}, 1.10, X)
        room, w, _ = _short_room(monkeypatch, "on")
        w._got(KEY, "1", ask_wall | {"book_at": 999.0, "book_mid": 1.0})
        assert (room.shorts.did, room.counts) == ([], {})

    def test_shadow_counts_the_hold_and_moves_nothing(self, monkeypatch) -> None:
        room, w, posts = _short_room(monkeypatch, "shadow", partial_done=True, trailing=True,
                                     stop=1.0)  # fmt: skip
        for _ in range(3):
            w._got(KEY, "1", ASKS_STACK)
        assert room.counts == {"book_exit_would_hold": 1}
        assert (room.shorts.did, posts) == ([], [])

    def test_on_holds_a_short_s_trail_while_asks_stack(self, monkeypatch) -> None:
        room, w, posts = _short_room(monkeypatch, "on", partial_done=True, trailing=True,
                                     stop=1.0)  # fmt: skip
        for _ in range(3):
            w._got(KEY, "1", ASKS_STACK)
        assert room.shorts.did == [("hold", 1.02)]
        assert posts == ["held: asks stacking"]

    def test_control_bids_stacking_do_not_hold_a_short(self, monkeypatch) -> None:
        room, w, _ = _short_room(monkeypatch, "on", partial_done=True, trailing=True, stop=1.0)
        for _ in range(3):
            w._got(KEY, "1", ASKS_STACK | {"imb1": 0.7})
        assert (room.shorts.did, room.counts) == ([], {})


class TestShortWatchInTheEngine:
    """The 60 s reading runs on an open short, notes `trade_book` on the short side, and in
    shadow buys nothing back; turned on - the control - the same wall covers half at market."""

    def covers(self, monkeypatch, mode: str):
        _mode(monkeypatch, mode)
        notes: list[dict] = []
        monkeypatch.setattr(_book, "refusal", lambda _s, **kw: notes.append(kw))
        answering(monkeypatch, 1.0, bids=WALL_BIDS)
        e, p, _ = run()
        market = [o for o in e.cache.orders(instrument_id=ZKP.id)
                  if o.side == OrderSide.BUY and o.order_type == OrderType.MARKET]  # fmt: skip
        return p, market, notes

    def test_shadow_reads_the_short_and_covers_nothing(self, monkeypatch) -> None:
        p, market, notes = self.covers(monkeypatch, "shadow")
        assert p.why == ""
        assert any(n["why"] == "trade_book" and n["side"] == -1 for n in notes)
        assert p.counts.get("book_exit_would_take_half", 0) >= 1
        assert "book_exit_take_half" not in p.counts
        assert market == []

    def test_control_on_covers_half_at_the_wall(self, monkeypatch) -> None:
        p, market, _ = self.covers(monkeypatch, "on")
        assert p.counts.get("book_exit_take_half", 0) == 1
        assert len(market) == 1


# ---- the perp longs the venue chooser places: the same limits for the long side ----

#: Asks with a wall at +0.5%, 6x the median near ask: what a perp long's take-half exit reads.
WALL_ASKS = [(1.001, 1000.0), (1.003, 1000.0), (1.005, 6000.0), (1.008, 1000.0), (1.06, 9000.0)]


class PerpLongProbe(LongProbe):
    """`LongProbe` with spot's book read fresh and deep beside the call, where `_book_for` is."""

    def on_bar(self, bar) -> None:
        if bar.bar_type.instrument_id == SPOT_ZKP.id and self.seen + 1 == self.at:
            self._books[SPOT] = (0, SPOT_BOOK | {"book_at": self.clock.timestamp()})
        super().on_bar(bar)


def perp_long(monkeypatch, **answer):
    monkeypatch.setenv("TRADING_ROOM_LONG_VENUE", "auto")
    monkeypatch.setattr(test_room_venue, "LongProbe", PerpLongProbe)
    asked = answering(monkeypatch, **answer)
    e, p = run_long([1.0] * 6, monkeypatch=monkeypatch)
    return e, p, asked, _buys(e, ZKP), _buys(e, SPOT_ZKP)


class TestPerpLongEntry:
    def test_control_a_healthy_perp_book_buys_the_perp_whole(self, monkeypatch) -> None:
        _, p, asked, perp_buys, spot_buys = perp_long(monkeypatch, delay=1.0)
        assert len(perp_buys) == 2
        assert spot_buys == []
        assert set(asked) == {str(ZKP.id)}
        assert book_counts(p) == {}

    def test_thin_asks_cut_the_perp_long_to_the_cap_and_the_alert_says_so(self, monkeypatch):
        *_, whole, _ = perp_long(monkeypatch, delay=1.0)
        meant = notional(whole)
        ask_usd2 = _book.book_view(BIDS, ASKS, 1.0)["ask_usd2"]
        thin = [(f, q * 0.6 * meant / (0.15 * ask_usd2)) for f, q in ASKS]
        _, p, _, perp_buys, spot_buys = perp_long(monkeypatch, delay=1.0, asks=thin)
        assert notional(perp_buys) == pytest.approx(0.6 * meant, rel=0.05)
        assert spot_buys == []
        assert book_counts(p) == {"book_capped": 1}
        assert "capped to book depth (60%)" in text(p.sent[0])

    def test_control_thin_bids_do_not_cut_a_perp_long(self, monkeypatch) -> None:
        *_, whole, _ = perp_long(monkeypatch, delay=1.0)
        thin = [(f, q * 0.001) for f, q in BIDS]
        _, p, _, perp_buys, _ = perp_long(monkeypatch, delay=1.0, bids=thin)
        assert [(o.price, o.quantity) for o in perp_buys] == [(o.price, o.quantity) for o in whole]
        assert book_counts(p) == {}

    def test_no_perp_book_buys_nothing_and_does_not_fall_back_to_spot(self, monkeypatch):
        _, p, _, perp_buys, spot_buys = perp_long(monkeypatch, delay=None)
        assert (perp_buys, spot_buys) == ([], [])
        assert book_counts(p) == {"book_absent": 1}

    def test_a_stale_perp_book_refuses_though_spot_s_is_fresh(self, monkeypatch) -> None:
        _, p, _, perp_buys, spot_buys = perp_long(monkeypatch, delay=1.0, age=31.0)
        assert (perp_buys, spot_buys) == ([], [])
        assert book_counts(p) == {"book_stale": 1}


class TestPerpLongWatch:
    """The 60 s reading runs on an open perp long with the spot longs' exits: shadow counts the
    early half at an ask wall and sells nothing; turned on - the control - it sells half."""

    def sells(self, monkeypatch, mode: str):
        _mode(monkeypatch, mode)
        notes: list[dict] = []
        monkeypatch.setattr(_book, "refusal", lambda _s, **kw: notes.append(kw))
        e, p, *_ = perp_long(monkeypatch, delay=1.0, asks=WALL_ASKS)
        market = [o for o in e.cache.orders(instrument_id=ZKP.id)
                  if o.side == OrderSide.SELL and o.order_type == OrderType.MARKET]  # fmt: skip
        return p, market, notes

    def test_shadow_reads_the_perp_long_and_sells_nothing(self, monkeypatch) -> None:
        p, market, notes = self.sells(monkeypatch, "shadow")
        assert p.perp_longs.trades
        assert any(n["why"] == "trade_book" and n["symbol"] == str(ZKP.id) for n in notes)
        assert p.counts.get("book_exit_would_take_half", 0) >= 1
        assert "book_exit_take_half" not in p.counts
        assert market == []

    def test_control_on_sells_half_at_the_wall(self, monkeypatch) -> None:
        p, market, _ = self.sells(monkeypatch, "on")
        assert p.counts.get("book_exit_take_half", 0) == 1
        assert len(market) == 1
