"""`room` and the order book: the depth cap on a call's entry, and the readings during a trade.

Room's entries rest as limits in its zone - buys for a long, sells for a short - so they pay no
spread and are checked on depth and age only. A perp call reads its perp's book, never spot's.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from typing import Any

from nautilus_trader.model.identifiers import InstrumentId

from ...risk import bookguard
from ...risk.bookguard import Verdict
from .. import _book
from .. import _signal as sig
from . import _signal
from ._calls import Call

RULE = "room"
#: Room's trade books by attribute: the spot longs, the perp shorts, the perp longs.
HELD = ("calls", "shorts", "perp_longs")


def guard(room: Any, call: Call, book: dict | None, side: int = 1) -> Callable[[float], Verdict]:
    """What `place` asks with the call's whole notional in the quote; `book` is the reading of
    `call.instrument_id`'s own book."""

    def ask(notional: float) -> Verdict:
        instrument = room.cache.instrument(call.instrument_id)
        return _book.guard(
            room, RULE, book, instrument, side=side, notional=notional, stop_fraction=0.0,
            style="limit",
        )  # fmt: skip

    return ask


def watch(room: Any, name: str = "calls") -> _book.Watch:
    """The trades of `room.<name>`: `calls` the spot longs, `shorts`, or `perp_longs`."""
    held_by = lambda: getattr(room, name)  # noqa: E731
    side = -1 if name == "shorts" else 1
    perp = name != "calls"
    them, ours = ("sell", "bids") if side > 0 else ("buy", "asks")

    def held() -> dict[str, tuple[Any, str]]:
        return {
            key: (InstrumentId.from_str(key), str(t.id))
            for key, t in held_by().trades.items()
            if t.status == "open" and not t.closing
        }

    def then(key: str, reading: dict | None, history: deque) -> None:
        book = held_by()
        trade = book.trades.get(key)
        if trade is None or trade.status != "open" or trade.closing or reading is None:
            return
        if not _book.fresh(room, reading):
            return
        x, r = bookguard.exits(), book.rules
        price = float(reading["book_mid"])
        if r.partial and not trade.partial_done:
            if bookguard.wall_blind(reading, x, side):
                _book.count(room, "book_wall_blind")
            take = trade.entry * (1 + side * r.partial_at)
            wall = bookguard.wall_ahead(reading, take, x, side)
            if wall and _book.exit_rule(room, RULE, "take_half", wall, side):
                if book.partial_now(trade, price):
                    _post(room, key, "TOOK HALF", f"closed: {them} wall ahead", perp)
                return
        if trade.trailing and bookguard.stacking(history, x, side):
            want = bookguard.held_stop(trade.stop, trade.first_stop, price, x, side)
            if want is None:
                return
            share = reading["imb1"] if side > 0 else 1 - reading["imb1"]
            detail = f"{ours} {share:.0%} within 1%, stop {trade.stop} to {want}"
            if _book.exit_rule(room, RULE, "hold", detail, side):
                until = book.now_ms() + int(x.every_s * 1000)
                book.hold(trade, want, until)
                _post(room, key, "HELD", f"held: {ours} stacking", perp)

    tag = "" if name == "calls" else f"-{name}"
    return _book.Watch(room, RULE, room.snapshots, held, then, side, tag)


def _post(room: Any, key: str, verb: str, words: str, perp: bool = False) -> None:
    instrument = room.cache.instrument(InstrumentId.from_str(key))
    if instrument is not None and (perp or sig.spot(instrument)):
        sig.publish(room, _signal.book_exit(instrument, verb, words))
