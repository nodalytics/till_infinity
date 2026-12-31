"""The order book as a limit on room and NFI: a depth cap, spread against the stop, a fault rest,
and the three in-trade exits, each beside a control that lets an ordinary book through.

Without these, a cap that refused everything and one that refused nothing would read the same
from the journal: each gate here is shown both binding and not binding on one fixture.
"""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from nautilus_trader.model.identifiers import InstrumentId

from till_infinity.risk import bookguard
from till_infinity.risk.bookguard import Exits, Limits, book_guard
from till_infinity.strategies import _book
from till_infinity.strategies.nfi import _nfi
from till_infinity.strategies.room import _book_exits

CFG = Limits()
#: The KAT alert as read: bids 70% / 64%, $62.0k bids and $35.1k asks within 2%, 45 bp.
KAT = {"imb1": 0.70, "imb2": 0.64, "bid_usd2": 62_000, "ask_usd2": 35_100, "spread_bps": 45.0}
#: The ZKC alert: $40.8k / $20.6k within 2%, 6 bp.
ZKC = {"imb1": 0.65, "imb2": 0.66, "bid_usd2": 40_800, "ask_usd2": 20_600, "spread_bps": 6.0}


def guard(reading, notional=1_000.0, stop=0.0, style="market", side=1, age=1.0, floor=0.0):
    return book_guard(reading, side, notional, stop, style, CFG, age_s=age, min_notional=floor)


class TestFaultRest:
    def test_no_book_refuses_and_never_falls_back_to_uncapped(self) -> None:
        assert guard(None).reason == "book_absent"
        assert guard({}).reason == "book_absent"
        assert guard(ZKC, age=None).reason == "book_absent"
        assert guard(ZKC, notional=1e9, age=None).notional == 0.0

    def test_a_book_older_than_the_limit_refuses(self) -> None:
        got = guard(ZKC, age=CFG.max_age_s + 1)
        assert (got.reason, got.notional) == ("book_stale", 0.0)

    def test_a_reading_without_its_depth_band_refuses(self) -> None:
        """A quote with no USD rate drops the USD keys: absent depth is not infinite depth."""
        assert guard({"spread_bps": 6.0, "imb1": 0.6}).reason == "book_absent"

    def test_control_a_fresh_full_book_lets_the_entry_through_whole(self) -> None:
        got = guard(ZKC, notional=1_000.0, age=CFG.max_age_s - 1)
        assert (got.reason, got.notional, got.detail) == ("", 1_000.0, "")


class TestDepthCap:
    def test_a_buy_over_the_cap_is_cut_to_it_against_the_asks(self) -> None:
        got = guard(KAT, notional=10_000.0, style="limit")
        assert not got.refused
        assert got.notional == pytest.approx(0.15 * 35_100)
        assert bookguard.scale(got, 10_000.0) == pytest.approx(0.5265)

    def test_a_sell_is_cut_against_the_bids(self) -> None:
        got = guard(KAT, notional=20_000.0, style="limit", side=-1)
        assert got.notional == pytest.approx(0.15 * 62_000)

    def test_control_a_buy_inside_the_cap_is_untouched(self) -> None:
        got = guard(KAT, notional=5_000.0, style="limit")
        assert (got.notional, got.detail) == (5_000.0, "")

    def test_a_cap_under_the_minimum_fill_skips_the_trade(self) -> None:
        got = guard(KAT, notional=0.15 * 35_100 / 0.2, style="limit")
        assert (got.reason, got.notional) == ("book_thin", 0.0)

    def test_a_cap_under_the_venue_minimum_skips_the_trade(self) -> None:
        thin = KAT | {"ask_usd2": 30.0}
        assert guard(thin, notional=7.0, style="limit", floor=5.0).reason == "book_thin"
        control = guard(KAT | {"ask_usd2": 40.0}, notional=7.0, style="limit", floor=5.0)
        assert control.notional == pytest.approx(6.0)


class TestSpread:
    def test_a_market_entry_refuses_a_spread_over_its_share_of_the_stop(self) -> None:
        """A 1% stop allows 15 bp: KAT's 45 bp refuses, ZKC's 6 bp passes."""
        assert guard(KAT, notional=100.0, stop=0.01).reason == "book_spread"
        assert not guard(ZKC, notional=100.0, stop=0.01).refused

    def test_with_no_stop_the_spread_is_held_to_the_bp_ceiling(self) -> None:
        assert guard(KAT, notional=100.0).reason == "book_spread"
        assert not guard(KAT | {"spread_bps": 39.0}, notional=100.0).refused

    def test_control_a_resting_limit_pays_no_spread_and_is_not_refused_on_it(self) -> None:
        """Room's case: the 45 bp KAT call still rests its buys."""
        assert not guard(KAT, notional=100.0, stop=0.01, style="limit").refused


class TestSettings:
    def test_defaults(self, monkeypatch) -> None:
        for name in ("DEPTH_CAP", "DEPTH_BAND", "MAX_AGE_S", "EXITS"):
            monkeypatch.delenv(f"TRADING_BOOK_{name}", raising=False)
        bookguard.limits.cache_clear()
        bookguard.exits.cache_clear()
        assert bookguard.limits() == Limits()
        assert bookguard.exits().mode == "shadow"

    @pytest.mark.parametrize(
        ("name", "value"),
        [("TRADING_BOOK_DEPTH_BAND", "3"), ("TRADING_BOOK_DEPTH_CAP", "0"),
         ("TRADING_BOOK_EXITS", "maybe"), ("TRADING_BOOK_MIN_FILL", "2"),
         ("TRADING_BOOK_WALL_RANGE", "0.5")],
    )  # fmt: skip
    def test_a_bad_value_refuses_at_start(self, monkeypatch, name, value) -> None:
        monkeypatch.setenv(name, value)
        bookguard.limits.cache_clear()
        bookguard.exits.cache_clear()
        read = bookguard.exits if name == "TRADING_BOOK_EXITS" else bookguard.limits
        with pytest.raises(ValueError, match=name):
            read()
        bookguard.limits.cache_clear()
        bookguard.exits.cache_clear()

    def test_a_take_half_band_past_the_wall_range_refuses_at_start(self, monkeypatch) -> None:
        """The exit would read `near_wall` from a search that never reached it."""
        monkeypatch.setenv("TRADING_BOOK_WALL_RANGE", "2")
        for near, ok in (("0.05", False), ("0.02", True)):
            monkeypatch.setenv("TRADING_BOOK_WALL_NEAR", near)
            bookguard.limits.cache_clear()
            bookguard.exits.cache_clear()
            if ok:
                assert bookguard.exits().wall_near == 0.02
            else:
                with pytest.raises(ValueError, match="TRADING_BOOK_WALL_NEAR"):
                    bookguard.exits()
        bookguard.limits.cache_clear()
        bookguard.exits.cache_clear()


# ---- during the trade ----

X = Exits()


def wall(pct=0.5, usd=6_000, median_usd=1_000, price=1.0):
    return {
        "near_wall_usd": usd,
        "near_wall_pct": pct,
        "ask_median_usd": median_usd,
        "book_mid": price,
    }


class TestExitRules:
    def test_a_wall_near_and_under_the_take_half_level_fires(self) -> None:
        assert bookguard.wall_ahead(wall(), 1.10, X)

    @pytest.mark.parametrize(
        ("reading", "take"),
        [(wall(usd=2_000), 1.10), (wall(pct=1.5), 1.10), (wall(), 1.004), (wall(pct=-0.2), 1.1)],
        ids=["small", "far", "past-take-half", "below"],
    )
    def test_control_no_wall_or_one_not_in_the_way_does_not(self, reading, take) -> None:
        assert not bookguard.wall_ahead(reading, take, X)

    def test_a_bigger_wall_further_out_does_not_hide_the_near_one(self) -> None:
        """`wall_*` reaches 12% for the alert; the rule reads the biggest ask within 1%."""
        bids = [(0.999, 1000.0)]
        asks = [(1.001, 100.0), (1.002, 100.0), (1.005, 2000.0), (1.08, 90_000.0)]
        view = _book.book_view(bids, asks) | {"book_mid": 1.0}
        assert view["wall_pct"] == 8.0
        assert "at +0.50%" in bookguard.wall_ahead(view, 1.10, X)
        assert not bookguard.wall_ahead(view | {"near_wall_usd": 150}, 1.10, X)

    def test_a_bid_wall_under_the_mid_and_above_a_short_s_take_fires(self) -> None:
        """The mirror for room's perp shorts, read from the same book_view."""
        bids = [(0.999, 100.0), (0.998, 100.0), (0.995, 2000.0), (0.92, 90_000.0)]
        view = _book.book_view(bids, [(1.001, 1000.0)]) | {"book_mid": 1.0}
        assert view["bid_wall_pct"] == -8.0
        assert "bid wall 1990 at -0.50%" in bookguard.wall_ahead(view, 0.90, X, side=-1)
        assert not bookguard.wall_ahead(view, 0.996, X, side=-1)
        assert not bookguard.wall_ahead(view, 0.90, X)

    def test_a_tight_book_with_its_wall_at_the_touch_is_valid_and_the_wall_seen(self) -> None:
        """0.01 at 100,000 is 0.001 bp and rounds to 0; a rounded 0 is not a crossed book."""
        view = _book.book_view(
            [(99_999.99, 0.01)],
            [(100_000.0, 0.5), (100_050.0, 0.01), (100_100.0, 0.01), (100_150.0, 0.01)],
        )
        reading = view | {"book_mid": 99_999.995}
        assert (view["spread_bps"], view["near_wall_pct"]) == (0.0, 0.0)
        assert bookguard.invalid(reading) == ""
        assert not guard(reading, notional=100.0, style="limit").refused
        assert "ask wall 50000 at +0.00%" in bookguard.wall_ahead(reading, 101_000.0, X)

    def test_control_a_crossed_book_is_refused_raw_and_rounded(self) -> None:
        assert _book.book_view([(100_000.01, 1.0)], [(100_000.0, 1.0)]) == {}
        assert guard(ZKC | {"spread_bps": -0.5}).reason == "book_absent"

    def test_stacking_needs_every_one_of_the_last_readings(self) -> None:
        up = {"imb1": 0.70}
        assert bookguard.stacking(deque([up, up, up]), X)
        assert not bookguard.stacking(deque([up, None, up, up][-3:]), X)
        assert not bookguard.stacking(deque([up, {"imb1": 0.60}, up]), X)
        assert not bookguard.stacking(deque([up, up]), X)

    def test_pressing_reads_the_ask_share(self) -> None:
        down = {"imb1": 0.25}
        assert bookguard.pressing(deque([down] * 3), X)
        assert not bookguard.pressing(deque([{"imb1": 0.35}] * 3), X)

    def test_a_held_stop_never_falls_under_the_first_stop(self) -> None:
        assert bookguard.held_stop(1.00, 0.93, 1.005, X) == pytest.approx(0.98)
        assert bookguard.held_stop(0.94, 0.93, 0.941, X) == 0.93
        assert bookguard.held_stop(0.93, 0.93, 0.931, X) is None
        assert bookguard.held_stop(1.00, 0.93, 1.10, X) is None


class _Log:
    def info(self, _msg: str) -> None:
        pass


def _fake(**kw):
    clock = SimpleNamespace(timestamp=lambda: 1_000.0)
    return SimpleNamespace(clock=clock, log=_Log(), msgbus=None, counts={}, **kw)


def _mode(monkeypatch, mode: str) -> None:
    monkeypatch.setattr(bookguard, "exits", lambda: Exits(mode=mode))


PRESSING = {"imb1": 0.2, "book_at": 999.0, "book_mid": 0.95}


class TestNfiCut:
    def arm(self, monkeypatch, mode: str, stop: float = _nfi.NAN):
        _mode(monkeypatch, mode)
        left: list[str] = []
        monkeypatch.setattr(_nfi, "leave", lambda _s, why: left.append(why))
        held = _nfi.Held(position_id="P-1", entry=1.0, peak=1.0, stop=stop)
        s = _fake(held=held, config=SimpleNamespace(instrument_id="X.BINANCE"), book=None)
        return s, _nfi.watch(s, "nfi_v2"), left

    def test_shadow_counts_the_cut_and_places_nothing(self, monkeypatch) -> None:
        s, w, left = self.arm(monkeypatch, "shadow")
        for _ in range(3):
            w._got("X.BINANCE", "P-1", PRESSING)
        assert s.counts == {"book_exit_would_cut": 1}
        assert left == []

    def test_on_sells_the_loser(self, monkeypatch) -> None:
        _, w, left = self.arm(monkeypatch, "on")
        for _ in range(3):
            w._got("X.BINANCE", "P-1", PRESSING)
        assert left == [_nfi.SELLERS]
        assert _nfi.exit_reason(_nfi.SELLERS) == "closed: sellers pressing"

    @pytest.mark.parametrize(
        ("readings", "stop"),
        [([PRESSING, None, PRESSING, PRESSING][1:], _nfi.NAN),
         ([PRESSING | {"book_mid": 1.05}] * 3, _nfi.NAN),
         ([PRESSING] * 3, 0.9),
         ([PRESSING | {"book_at": 900.0}] * 3, _nfi.NAN)],
        ids=["gap", "in-profit", "has-a-stop", "stale"],
    )  # fmt: skip
    def test_control_nothing_fires_off_its_conditions(self, monkeypatch, readings, stop) -> None:
        s, w, left = self.arm(monkeypatch, "on", stop)
        for r in readings:
            w._got("X.BINANCE", "P-1", r)
        assert (s.counts, left) == ({}, [])


class _Calls:
    def __init__(self, trade) -> None:
        self.trades = {"K.BINANCE": trade}
        self.rules = SimpleNamespace(partial=0.5, partial_at=0.10)
        self.did: list[tuple] = []

    def partial_now(self, trade, px) -> bool:
        self.did.append(("half", px))
        return True

    def hold(self, trade, want, until) -> None:
        self.did.append(("hold", round(want, 6)))

    def now_ms(self) -> int:
        return 0


def _room(monkeypatch, mode: str, **trade):
    _mode(monkeypatch, mode)
    posts: list[str] = []
    monkeypatch.setattr(_book_exits, "_post", lambda _r, _k, _v, words, _s=1: posts.append(words))
    t = SimpleNamespace(id=1, status="open", closing="", entry=1.0, partial_done=False,
                        trailing=False, stop=0.93, first_stop=0.93)  # fmt: skip
    t.__dict__.update(trade)
    room = _fake(calls=_Calls(t), snapshots=None)
    return room, _book_exits.watch(room), posts


WALL = wall(pct=0.5) | {"imb1": 0.5, "book_at": 999.0}


class TestRoomExits:
    def test_shadow_counts_the_early_half_and_sells_nothing(self, monkeypatch) -> None:
        room, w, posts = _room(monkeypatch, "shadow")
        w._got("K.BINANCE", "1", WALL)
        assert room.counts == {"book_exit_would_take_half": 1}
        assert (room.calls.did, posts) == ([], [])

    def test_on_takes_the_half_and_says_why(self, monkeypatch) -> None:
        room, w, posts = _room(monkeypatch, "on")
        w._got("K.BINANCE", "1", WALL)
        assert room.calls.did == [("half", 1.0)]
        assert posts == ["closed: sell wall ahead"]

    def test_control_a_taken_half_or_no_wall_does_nothing(self, monkeypatch) -> None:
        room, w, _ = _room(monkeypatch, "on", partial_done=True)
        w._got("K.BINANCE", "1", WALL)
        room2, w2, _ = _room(monkeypatch, "on")
        w2._got("K.BINANCE", "1", WALL | {"near_wall_usd": 1_500})
        assert (room.calls.did, room2.calls.did, room.counts, room2.counts) == ([], [], {}, {})

    def test_on_holds_a_trailed_stop_while_bids_stack(self, monkeypatch) -> None:
        stack = {"imb1": 0.7, "book_at": 999.0, "book_mid": 1.005}
        room, w, posts = _room(monkeypatch, "on", partial_done=True, trailing=True, stop=1.0)
        for _ in range(3):
            w._got("K.BINANCE", "1", stack)
        assert room.calls.did == [("hold", 0.98)]
        assert posts == ["held: bids stacking"]

    def test_control_bids_not_stacking_let_the_trail_fire(self, monkeypatch) -> None:
        thin = {"imb1": 0.55, "book_at": 999.0, "book_mid": 1.005}
        room, w, _ = _room(monkeypatch, "on", partial_done=True, trailing=True, stop=1.0)
        for _ in range(3):
            w._got("K.BINANCE", "1", thin)
        assert (room.calls.did, room.counts) == ([], {})


def test_the_guard_is_skipped_only_where_no_book_can_be_read(monkeypatch) -> None:
    """A backtest has no venue to answer a snapshot; live, the same call with no book refuses,
    is counted under its reason, and a fresh book is let through."""
    instrument = SimpleNamespace(min_notional=None, id="X.BINANCE")
    s = _fake()

    def ask(reading):
        return _book.guard(s, "r", reading, instrument, side=1, notional=100.0,
                           stop_fraction=0.0, style="market")  # fmt: skip

    assert not ask(None).refused
    monkeypatch.setattr(_book, "live", lambda _clock: True)
    monkeypatch.setattr(_book._spot, "usd_per", lambda _s, _i: 1.0)
    assert ask(None).reason == "book_absent"
    assert ask(ZKC | {"book_at": 1_000.0 - 31}).reason == "book_stale"
    assert not ask(ZKC | {"book_at": 999.0}).refused
    assert s.counts == {"book_absent": 1, "book_stale": 1}


class TestNfiRecheckAtSend:
    """The universe, one-bet and book-cap checks run again when the snapshot answers: another
    desk may take the coin while this entry waits, and the entry must not slip past it."""

    def arm(self, monkeypatch, *, taken_meanwhile: bool):
        monkeypatch.setattr(_nfi, "stop_below", lambda _s, _p: 0.0)
        monkeypatch.setattr(_nfi, "decision", lambda _s, **_kw: [])
        monkeypatch.setattr(_nfi, "announce", lambda *_a, **_kw: None)
        monkeypatch.setattr(_nfi, "out_of_universe", lambda *_a: False)
        monkeypatch.setattr(_nfi._booking, "refused", lambda *_a: False)
        monkeypatch.setattr(_nfi, "taken", lambda *_a: taken_meanwhile)
        answers: list = []
        sent: list = []
        order = SimpleNamespace(client_order_id="O-1")
        s = _fake(
            held=_nfi.Held(), instrument=SimpleNamespace(min_notional=None, id="X.BINANCE"),
            config=SimpleNamespace(instrument_id="X.BINANCE"),
            cache=SimpleNamespace(order=lambda _i: None),
            book=SimpleNamespace(ask=lambda _iid, then: answers.append(then)),
            order_factory=SimpleNamespace(market=lambda *_a, **_kw: order),
            submit_order=sent.append,
        )  # fmt: skip
        s.counts = {"entries": 0}
        _nfi.send(s, "nfi_v2", 1.0, 10, "e1", "", {}, 1.0)
        assert s.held.asking
        answers[0](None)
        return s, sent

    def test_a_coin_taken_while_the_book_was_read_is_not_entered(self, monkeypatch) -> None:
        s, sent = self.arm(monkeypatch, taken_meanwhile=True)
        assert sent == []
        assert s.counts["taken_while_reading"] == 1

    def test_control_a_single_entry_goes_through(self, monkeypatch) -> None:
        s, sent = self.arm(monkeypatch, taken_meanwhile=False)
        assert len(sent) == 1
        assert s.counts == {"entries": 1}


class TestSnapshotRequests:
    """What room and NFI ask each venue for. Past Bybit spot's 200 the adapter clamps and warns
    on every request; off Binance's list it logs an error and sends no book, so the entry that
    waited on it refuses as `book_absent`."""

    def asked(self, monkeypatch, instrument: str, depth: int = 500) -> list[int]:
        monkeypatch.setattr(_book, "live", lambda _clock: True)
        sent: list[int] = []
        s = _fake(request_order_book_snapshot=lambda _iid, limit: sent.append(limit))
        s.clock.utc_now = lambda: datetime(2026, 12, 31, tzinfo=UTC)
        s.clock.set_time_alert = lambda **_kw: None
        _book.Snapshots(s, "room", depth).ask(InstrumentId.from_str(instrument), lambda _r: None)
        return sent

    @pytest.mark.parametrize(
        ("instrument", "depth", "venue_max"),
        [("PEPEUSDT-SPOT.BYBIT", 500, 200), ("PEPEUSDT-LINEAR.BYBIT", 500, 500),
         ("PEPEUSDT.BINANCE", 500, 1000), ("PEPEUSDT-PERP.BINANCEFUT", 200, 1000)],
    )  # fmt: skip
    def test_each_venue_is_asked_a_depth_it_serves(self, monkeypatch, instrument, depth, venue_max):
        (sent,) = self.asked(monkeypatch, instrument, depth)
        assert sent <= venue_max
        if "BINANCE" in instrument:
            assert sent in _book.BINANCE_DEPTHS
            assert sent >= depth

    def test_control_a_venue_allowing_more_keeps_the_depth(self, monkeypatch) -> None:
        """Linear serves 500 and the wall search to 12% needs it: 200 levels reached 3.7% on a
        mid-cap perp where 500 reached 10%. Only spot is cut."""
        assert self.asked(monkeypatch, "PEPEUSDT-LINEAR.BYBIT") == [500]
        assert self.asked(monkeypatch, "PEPEUSDT-SPOT.BYBIT") == [200]


def test_room_s_signal_snapshot_on_bybit_spot_is_asked_within_its_cap(monkeypatch) -> None:
    """The scan's own snapshot beside a signal, the other path that asks with `book_depth`."""
    from till_infinity.strategies.room.room import Room

    sent: list[int] = []
    room = SimpleNamespace(
        _pending={}, _live=lambda: True, _alert=lambda *_a: None,
        config=SimpleNamespace(book_depth=500),
        request_order_book_snapshot=lambda _iid, limit: sent.append(limit),
    )  # fmt: skip
    for symbol in ("PEPEUSDT-SPOT.BYBIT", "PEPEUSDT-LINEAR.BYBIT"):
        Room._ask_book(room, InstrumentId.from_str(symbol), {"hour": 7})
    assert sent == [200, 500]


class TestWatchCadence:
    """A shadow exit only counts, so its readings come every `SHADOW_EVERY_S`; with exits on,
    the hold and the early half act on `every_s`, and that cadence must not be stretched."""

    def interval(self, monkeypatch, mode: str, every_s: float = 60.0) -> float:
        monkeypatch.setattr(bookguard, "exits", lambda: Exits(mode=mode, every_s=every_s))
        monkeypatch.setattr(_book, "live", lambda _clock: True)
        timers: list[float] = []
        s = _fake(id="room-1")
        s.clock.set_timer = lambda name, interval, callback: timers.append(interval.total_seconds())
        _book.Watch(s, "room", None, dict, lambda *_a: None).start()
        return timers[0] if timers else 0.0

    def test_shadow_reads_every_five_minutes(self, monkeypatch) -> None:
        assert self.interval(monkeypatch, "shadow") == _book.SHADOW_EVERY_S == 300.0

    def test_control_exits_on_keep_their_cadence(self, monkeypatch) -> None:
        assert self.interval(monkeypatch, "on") == 60.0
        assert self.interval(monkeypatch, "shadow", every_s=600.0) == 600.0
