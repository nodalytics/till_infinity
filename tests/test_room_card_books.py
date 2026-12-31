"""Every room card shows the coin's order book as it stood when the card was sent.

Only the BUY card carried the book, read once at the signal; a BOUGHT MORE, STOP RAISED,
TOOK HALF or CLOSED card, and every perp card, carried none.
"""

from __future__ import annotations

from types import SimpleNamespace

from _room_kit import coin
from test_room_short_orders import perp
from test_trade_signals import LEGS, ME, trade

from till_infinity.strategies.room import _signal
from till_infinity.strategies.room._calls import Rules
from till_infinity.strategies.room._perps import ShortRules, ShortTrade
from till_infinity.strategies.room.room import Room

BOOK = {"imb1": 0.70, "imb2": 0.64, "bid_usd2": 62_000, "ask_usd2": 35_100, "spread_bps": 45.0}
SHOWN = [
    ["Book", "bids 70% within 1% · 64% within 2%"],
    ["Depth", "$62.0k bids / $35.1k asks within 2%"],
    ["Spread", "45 bp"],
]
ATOM = perp("ATOMUSDT")


def held(**kw):
    return trade("scanner A", entry=0.0314, status="open", **kw)


def cards(book):
    rules, shorts = Rules(), ShortRules()
    t = held()
    done = trade("scanner A", entry=0.0314, pnl=1.0, status="closed", cost=10.0)
    p = ShortTrade(
        id=2, instrument=str(ATOM.id), source="scanner A-short", lo=0.99, hi=1.0, stop=1.07,
        first_stop=1.07, target_pct=0.15, added_ms=0, size=1.0, entry=1.0, leverage=3,
    )  # fmt: skip
    return {
        "news added": _signal.news(ME, t, "added", rules, book=book),
        "news trailing": _signal.news(ME, t, "trailing", rules, book=book),
        "took half": _signal.took_part(ME, t, 0.0345, rules, book=book),
        "closed": _signal.closed(ME, done, book=book),
        "perp news": _signal.news(ATOM, p, "added", rules, "isolated", book=book),
        "perp closed": _signal.closed(ATOM, p, "isolated", book=book),
        "short entry": _signal.short_entry(ATOM, p, [(1.0, 5.0)], shorts, book=book),
        "short closed": _signal.short_closed(ATOM, p, "isolated", book=book),
    }


def test_every_card_after_the_buy_carries_the_book_it_was_sent_with():
    for name, card in cards(BOOK).items():
        assert card["signal"].get("book") == SHOWN, name


def test_the_control_with_no_book_read_a_card_has_no_book_rows():
    """A snapshot that did not answer in time leaves the card as it was, never blank rows."""
    for name, card in cards(None).items():
        assert "book" not in card["signal"], name


def test_room_reads_the_book_when_it_sends_the_card():
    """The card is built from the snapshot's answer, not the one taken at the signal."""
    asked, sent = [], []
    stub = SimpleNamespace(
        cache=SimpleNamespace(instrument=lambda _iid: ME),
        snapshots=SimpleNamespace(ask=lambda iid, then: (asked.append(str(iid)), then(BOOK))),
        calls=SimpleNamespace(rules=SimpleNamespace(partial=0.5, partial_at=0.10)),
    )
    stub._card = lambda iid, build: Room._card(stub, iid, build)
    import till_infinity.strategies._signal as sig

    real = sig.publish
    sig.publish = lambda _s, p: sent.append(p)
    try:
        Room._closed(stub, trade("scanner A", entry=0.0314, pnl=1.0, status="closed", cost=10.0))
    finally:
        sig.publish = real
    assert asked == [str(ME.id)]
    assert sent[0]["signal"]["book"] == SHOWN


del LEGS, coin
