"""The order book beside a `room` signal and an NFI entry: read before the order, recorded, shown.

A reading the snapshot cannot give is absent, never zero; the order waits for the book, and no
book means no order. A deep book on either side changes no order, which is the control for the
depth cap; a thin one cuts the size and the alert says so.
"""

from __future__ import annotations

import functools
from datetime import timedelta

import pytest
import test_room_orders
from nautilus_trader.model.data import BookOrder, OrderBookDelta, OrderBookDeltas
from nautilus_trader.model.enums import BookAction, OrderSide
from test_trade_signals import LEGS, ME, PAIR, ROOM_A, nfi_run, room_scan, text, trade

from till_infinity.strategies import _book
from till_infinity.strategies import _signal as sig
from till_infinity.strategies.nfi import _nfi, nfi_v2, nfi_v3
from till_infinity.strategies.room import _calls, _signal
from till_infinity.strategies.room._calls import Call, Rules
from till_infinity.strategies.room.room import Room

#: Fractions of the price. Mid 1.0, spread 20 bp; 1% holds 1,994 of bids and 1,608.6 of asks.
BIDS = [(0.999, 1000.0), (0.995, 1000.0), (0.985, 2000.0), (0.96, 5000.0)]
ASKS = [(1.001, 600.0), (1.008, 1000.0), (1.03, 3000.0), (1.06, 9000.0)]
DEPTH = ("imb1", "imb2", "imb5", "top_imb", "spread_bps")
DEPTH += tuple(f"{side}_usd{n}" for side in ("bid", "ask") for n in (1, 2, 5))
BLOCK = """\
Book       bids 55% within 1% · 71% within 2%
Depth      $4.0k bids / $1.6k asks within 2%
Spread     20 bp · biggest ask $1.0k at +0.8%"""
READ = _book.book_view(BIDS, ASKS, 1.0)


def snapshot(instrument, price: float, bids=BIDS, asks=ASKS) -> OrderBookDeltas:
    deltas = [OrderBookDelta.clear(instrument.id, 0, 0, 0)]
    for side, rows in ((OrderSide.BUY, bids), (OrderSide.SELL, asks)):
        for k, (f, q) in enumerate(rows):
            order = BookOrder(side, instrument.make_price(price * f), instrument.make_qty(q), k + 1)
            deltas.append(OrderBookDelta(instrument.id, BookAction.ADD, order, 0, 0, 0, 0))
    return OrderBookDeltas(instrument.id, deltas)


def heavy(rows, by: float = 20.0):
    return [(f, q * by) for f, q in rows]


class TestReadings:
    def test_depth_share_spread_and_top_from_one_snapshot(self) -> None:
        assert _book.depth_view(BIDS, ASKS) == {
            "spread_bps": 20.0,
            "top_imb": 0.625,
            "bid_usd1": 1994, "ask_usd1": 1609, "imb1": 0.553,
            "bid_usd2": 3964, "ask_usd2": 1609, "imb2": 0.711,
            "bid_usd5": 8764, "ask_usd5": 4699, "imb5": 0.651,
        }  # fmt: skip

    def test_the_wall_and_ladder_are_kept_beside_them(self) -> None:
        assert (READ["wall_usd"], READ["wall_pct"], READ["ladder"]) == (1008, 0.8, 0.6)
        assert READ["imb1"] == 0.553

    def test_a_one_sided_or_crossed_book_has_no_mid_and_no_reading(self) -> None:
        """Absent, not zero: a share of 0 would read later as a book with no bids."""
        assert _book.depth_view(BIDS, []) == {}
        assert _book.depth_view([(1.01, 5.0)], [(1.0, 5.0)]) == {}
        assert not set(DEPTH) & set(_book.book_view(BIDS, [], 1.0))


class TestText:
    def test_the_book_block_sits_before_the_footer_and_nothing_else_moves(self) -> None:
        got = text(_signal.entry(ME, trade("scanner A"), LEGS, Rules(), btc=_UP, book=READ))
        assert got == ROOM_A.replace(
            "\n\nNot financial advice", f"\n\n{BLOCK}\n\nNot financial advice"
        )

    def test_without_a_book_the_message_is_unchanged(self) -> None:
        got = text(_signal.entry(ME, trade("scanner A"), LEGS, Rules(), btc=_UP, book=None))
        assert got == ROOM_A

    def test_the_not_taken_post_carries_the_same_block(self) -> None:
        call = Call(ME.id, 0.03085, 0.03196, 0.15, "scanner A")
        got = text(_signal.not_taken(ME, call, Rules(), "not enough free", btc=_UP, book=READ))
        assert got.startswith("⚪ NOT TAKEN · ME/USDT")
        assert got.endswith(f"\n\n{BLOCK}\n\nNot financial advice · ROOM")

    def test_a_reading_absent_drops_only_its_part(self) -> None:
        part = {k: v for k, v in READ.items() if k not in ("imb1", "wall_pct")}
        lines = text(_signal.entry(ME, trade("scanner A"), LEGS, Rules(), book=part)).splitlines()
        assert "Book       bids 71% within 2%" in lines
        assert "Spread     20 bp" in lines

    def test_nfi_gets_the_same_block_before_its_footer(self) -> None:
        args = (PAIR, nfi_v3.RULE, 43712.5, "e1+e3", 0.0, nfi_v3.EXITS)
        bare = text(_nfi.entry_signal(*args))
        got = text(_nfi.entry_signal(*args, book=READ))
        assert got == bare.replace(
            "\n\nNot financial advice", f"\n\n{BLOCK}\n\nNot financial advice"
        )
        assert got.endswith("Not financial advice · NFI v3")


_UP = {"d30": 0.04, "d7": 0.01}


# ---- room, in the engine, with a venue that answers the snapshot `delay` seconds on ----


def room_answering(monkeypatch, delay: float | None, bids=BIDS, asks=ASKS) -> None:
    """`delay` None: the venue never answers."""
    monkeypatch.setattr(_book, "live", lambda _clock: True)

    def request(self, iid, limit=None, **_kw) -> None:
        if delay is None:
            return
        held = self._pending.get(str(iid)) or [{"price": self.calls.trades[str(iid)].entry}]
        deltas = snapshot(self.cache.instrument(iid), float(held[0]["price"]), bids, asks)
        self.clock.set_time_alert(
            name=f"answer-{iid}",
            alert_time=self.clock.utc_now() + timedelta(seconds=delay),
            callback=lambda _event: self.on_historical_data(deltas),
        )

    monkeypatch.setattr(Room, "request_order_book_snapshot", request)


def depth_of(record: dict) -> dict:
    return {k: v for k, v in record.items() if k in DEPTH}


class TestRoomEngine:
    def test_a_book_inside_three_seconds_is_recorded_and_posted(self, monkeypatch) -> None:
        room_answering(monkeypatch, 1.0)
        _, room, got = room_scan()
        (record,) = room.signals
        assert set(DEPTH) <= set(record)
        assert record["imb1"] == READ["imb1"]
        assert len(got) == 1
        assert "Book       bids 55% within 1% · 71% within 2%" in text(got[0]).splitlines()

    def test_a_book_after_three_seconds_is_waited_for_and_posted_with_the_buys(
        self, monkeypatch
    ) -> None:
        room_answering(monkeypatch, 10.0)
        e, room, got = room_scan()
        assert set(DEPTH) <= set(room.signals[0])
        (post,) = got
        assert text(post).startswith("🟢 BUY")
        assert "\nBook       bids " in text(post)
        assert [o for o in e.cache.orders() if o.side == OrderSide.BUY]

    def test_no_book_buys_nothing_and_says_so(self, monkeypatch) -> None:
        """The fault rest: never an uncapped call because the snapshot did not come."""
        room_answering(monkeypatch, None)
        e, room, got = room_scan()
        assert depth_of(room.signals[0]) == {}
        assert not [o for o in e.cache.orders() if o.side == OrderSide.BUY]
        # The kit's breakout closes on a Saturday, so the weekend control counts it too.
        assert room.counts == {"book_absent": 1, "weekend_would_rest": 1}
        assert [text(p).splitlines()[0] for p in got] == ["⚪ NOT TAKEN · ZKP/USDT  (Binance Spot)"]

    def test_the_not_taken_post_waits_for_the_book_too(self, monkeypatch) -> None:
        room_answering(monkeypatch, 1.0)
        _, room, got = room_scan(usdt=1.0)
        (post,) = got
        assert text(post).startswith("⚪ NOT TAKEN")
        shown = [[label, value] for label, value in sig.book_rows(room.signals[0])]
        assert post["signal"]["book"] == shown
        assert "Spread     20 bp · biggest ask $1.1k at +0.8%" in text(post).splitlines()

    @pytest.mark.parametrize("side", ["asks", "bids"])
    def test_a_lopsided_book_buys_the_same_orders(self, monkeypatch, side) -> None:
        """The control for the depth cap: a book twenty times heavier on either side places
        the very orders the balanced book did."""

        def buys(bids, asks):
            room_answering(monkeypatch, 1.0, bids, asks)
            e, room, _ = room_scan()
            orders = [o for o in e.cache.orders() if o.side == OrderSide.BUY]
            return room.signals[0], [(o.price, o.quantity, o.status) for o in orders]

        _, balanced = buys(BIDS, ASKS)
        record, tilted = buys(BIDS, heavy(ASKS)) if side == "asks" else buys(heavy(BIDS), ASKS)
        assert record["taken"]
        assert balanced
        assert tilted == balanced
        assert record["imb2"] < 0.2 if side == "asks" else record["imb2"] > 0.9

    def test_thin_asks_cut_the_buys_to_the_cap_and_the_alert_says_so(self, monkeypatch) -> None:
        room_answering(monkeypatch, 1.0)
        e, room, _ = room_scan()
        buys = [o for o in e.cache.orders() if o.side == OrderSide.BUY]
        meant = sum(float(o.price) * float(o.quantity) for o in buys)
        price = float(room.signals[0]["price"])
        thin = [(f, q * 0.6 * meant / (0.15 * READ["ask_usd2"] * price)) for f, q in ASKS]
        room_answering(monkeypatch, 1.0, BIDS, thin)
        e, room, got = room_scan()
        buys = [o for o in e.cache.orders() if o.side == OrderSide.BUY]
        sent = sum(float(o.price) * float(o.quantity) for o in buys)
        assert sent == pytest.approx(0.6 * meant, rel=0.05)
        assert sent <= 0.15 * room.signals[0]["ask_usd2"] + 1e-6
        # The kit's breakout closes on a Saturday, so the weekend control counts it too.
        assert room.counts == {"book_capped": 1, "weekend_would_rest": 1}
        assert "Size       full · capped to book depth (60%)" in text(got[0]).splitlines()
        assert any("book_cap=0.6" in t for o in buys for t in o.tags)


# ---- the outcome joins its signal on (symbol, hour) ----


HOUR = 491_234


def test_the_close_is_noted_with_the_signal_hour_its_order_carries(monkeypatch) -> None:
    """Without the hour on both, a closed trade could not be matched to its book readings."""
    notes: list[dict] = []
    monkeypatch.setattr(test_room_orders, "Call", functools.partial(Call, hour=HOUR))
    monkeypatch.setattr(_calls, "refusal", lambda _s, **kw: notes.append(kw))
    e, p = test_room_orders.run([1.0, 1.0, 1.0, 0.97, 0.9, 0.8, 0.8, 0.8])
    buys = [o for o in e.cache.orders() if o.side == OrderSide.BUY]
    assert buys
    assert all(f"hour={HOUR}" in o.tags for o in buys)
    (closed,) = [n for n in notes if n["why"] == "closed"]
    assert (closed["symbol"], closed["hour"]) == ("ZKPUSDT", HOUR)
    assert closed["reason"] == p.calls.closed[-1].reason
    assert closed["r"] < 0


# ---- NFI: the snapshot is asked for before the entry, and the entry waits for it ----


def nfi_answering(monkeypatch, delay: float | None, asks=ASKS) -> tuple[list, list]:
    monkeypatch.setattr(_book, "live", lambda _clock: True)
    monkeypatch.setattr(_book._spot, "usd_per", lambda _s, _i: 1.0)
    notes: list[dict] = []
    monkeypatch.setattr(_book, "refusal", lambda _s, **kw: notes.append(kw))
    monkeypatch.setattr(_nfi, "refusal", lambda _s, **kw: notes.append(kw))
    asked: list[bool] = []

    def request(self, iid, limit=None, **_kw) -> None:
        asked.append(self.held.asking)
        if delay is None:
            return
        price = float(self.cache.bar(self.config.bar_type).close)
        deltas = snapshot(self.instrument, price, BIDS, asks)
        self.clock.set_time_alert(
            name=f"answer-{len(asked)}",
            alert_time=self.clock.utc_now() + timedelta(seconds=delay),
            callback=lambda _event: self.on_historical_data(deltas),
        )

    monkeypatch.setattr(nfi_v2.NfiV2, "request_order_book_snapshot", request)
    return notes, asked


def entries(got: list) -> list[str]:
    return [text(p) for p in got if not p["signal"]["head"].startswith(("✅", "🔻"))]


class TestNfiEngine:
    def test_every_entry_asks_before_its_order_and_posts_and_notes_the_book(
        self, monkeypatch
    ) -> None:
        notes, asked = nfi_answering(monkeypatch, 1.0)
        e, got = nfi_run()
        buys = [o for o in e.cache.orders() if o.side == OrderSide.BUY]
        assert len(buys) >= 5
        assert sum(asked) >= len(buys), "an entry sent without asking for its snapshot"
        assert all("\n\nBook       bids " in t for t in entries(got))
        noted = [n for n in notes if n["why"] == "entry_book"]
        assert [n["entry"] for n in noted] == [str(o.client_order_id) for o in buys]
        assert all(set(DEPTH) <= set(n) for n in noted)

    def test_no_book_enters_nothing_and_notes_the_fault(self, monkeypatch) -> None:
        """The fault rest, against the test above as its control on the same walk."""
        notes, asked = nfi_answering(monkeypatch, None)
        e, got = nfi_run()
        assert asked
        assert not [o for o in e.cache.orders() if o.side == OrderSide.BUY]
        assert entries(got) == []
        assert {n["why"] for n in notes} == {"book_absent"}

    def test_a_spread_over_the_ceiling_enters_nothing(self, monkeypatch) -> None:
        """No stop on this desk, so the 40 bp ceiling: asks 70 bp out refuse every entry."""
        wide = [(f + 0.006, q) for f, q in ASKS]
        notes, asked = nfi_answering(monkeypatch, 1.0, wide)
        e, _ = nfi_run()
        assert asked
        assert not [o for o in e.cache.orders() if o.side == OrderSide.BUY]
        assert {n["why"] for n in notes} == {"book_spread"}

    def test_thin_asks_cut_the_entry_and_the_alert_says_so(self, monkeypatch) -> None:
        nfi_answering(monkeypatch, 1.0)
        balanced, _ = nfi_run()
        first = next(o for o in balanced.cache.orders() if o.side == OrderSide.BUY)
        price = float(first.avg_px)
        meant = float(first.quantity) * price
        thin = [(f, q * 0.6 * meant / (0.15 * READ["ask_usd2"] * price)) for f, q in ASKS]
        # This walk's entries are under the pair's minimum notional, so that floor is lifted.
        real = _book.bookguard.book_guard
        monkeypatch.setattr(
            _book.bookguard, "book_guard", lambda *a, **k: real(*a, **(k | {"min_notional": 0.0}))
        )
        nfi_answering(monkeypatch, 1.0, thin)
        e, got = nfi_run()
        cut = next(o for o in e.cache.orders() if o.side == OrderSide.BUY)
        assert float(cut.quantity) == pytest.approx(0.6 * float(first.quantity), rel=0.05)
        assert "Size       capped to book depth (60%)" in entries(got)[0].splitlines()

    def test_a_lopsided_book_enters_the_same_trades(self, monkeypatch) -> None:
        """The control for the cap on NFI: the asks twenty times heavier change no entry."""
        nfi_answering(monkeypatch, 1.0)
        balanced, _ = nfi_run()
        notes, _ = nfi_answering(monkeypatch, 1.0, heavy(ASKS))
        tilted, _ = nfi_run()

        def fills(e):
            return [(o.side, o.quantity, o.ts_init) for o in e.cache.orders()]

        assert fills(tilted) == fills(balanced)
        assert all(n["imb2"] < 0.2 for n in notes if n["why"] == "entry_book")
