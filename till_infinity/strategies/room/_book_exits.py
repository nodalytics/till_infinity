"""`room` and the order book: the depth cap on a call's buys, and the readings during a trade.

Room's buys rest as limits in its zone, so it pays no spread and is checked on depth and age only.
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


def guard(room: Any, call: Call, book: dict | None) -> Callable[[float], Verdict]:
    """What `Calls.place` asks with the call's whole notional in the quote."""

    def ask(notional: float) -> Verdict:
        instrument = room.cache.instrument(call.instrument_id)
        return _book.guard(
            room, RULE, book, instrument, side=1, notional=notional, stop_fraction=0.0,
            style="limit",
        )  # fmt: skip

    return ask


def watch(room: Any) -> _book.Watch:
    def held() -> dict[str, tuple[Any, str]]:
        return {
            key: (InstrumentId.from_str(key), str(t.id))
            for key, t in room.calls.trades.items()
            if t.status == "open" and not t.closing
        }

    def then(key: str, reading: dict | None, history: deque) -> None:
        trade = room.calls.trades.get(key)
        if trade is None or trade.status != "open" or trade.closing or reading is None:
            return
        if not _book.fresh(room, reading):
            return
        x, r = bookguard.exits(), room.calls.rules
        price = float(reading["book_mid"])
        if r.partial and not trade.partial_done:
            if bookguard.wall_blind(reading, x):
                _book.count(room, "book_wall_blind")
            wall = bookguard.wall_ahead(reading, trade.entry * (1 + r.partial_at), x)
            if wall and _book.exit_rule(room, RULE, "take_half", wall):
                if room.calls.partial_now(trade, price):
                    _post(room, key, "TOOK HALF", "closed: sell wall ahead")
                return
        if trade.trailing and bookguard.stacking(history, x):
            want = bookguard.held_stop(trade.stop, trade.first_stop, price, x)
            if want is None:
                return
            detail = f"bids {reading['imb1']:.0%} within 1%, stop {trade.stop} to {want}"
            if _book.exit_rule(room, RULE, "hold", detail):
                until = room.calls.now_ms() + int(x.every_s * 1000)
                room.calls.hold(trade, want, until)
                _post(room, key, "HELD", "held: bids stacking")

    return _book.Watch(room, RULE, room.snapshots, held, then)


def _post(room: Any, key: str, verb: str, words: str) -> None:
    instrument = room.cache.instrument(InstrumentId.from_str(key))
    if instrument is not None and sig.spot(instrument):
        sig.publish(room, _signal.book_exit(instrument, verb, words))
