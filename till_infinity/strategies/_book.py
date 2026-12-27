"""The order book near the price at a signal: recorded beside it and shown, never a gate."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from datetime import timedelta
from typing import Any

from nautilus_trader.common.component import LiveClock
from nautilus_trader.model.data import OrderBookDeltas
from nautilus_trader.model.enums import BookAction, OrderSide

from . import _signal as sig
from . import _spot
from ._record import refusal

#: How long a signal's post waits for its snapshot, and how long its record does.
POST_WAIT = timedelta(seconds=3)
RECORD_WAIT = timedelta(seconds=20)

BANDS = (1, 2, 5)


def depth_view(
    bids: list[tuple[float, float]], asks: list[tuple[float, float]], usd: float = 1.0
) -> dict[str, float]:
    """USD and the bid share within 1, 2 and 5% of the mid, the spread in bp, and the L1 share.
    `usd` is USD per unit of the quote, so a BTC pair's depth reads in dollars too.

    A share is bid / (bid + ask), in 0..1. Empty when a side is missing or the book is crossed.
    """
    if not bids or not asks:
        return {}
    bid_px, bid_q = max(bids)
    ask_px, ask_q = min(asks)
    if ask_px < bid_px:
        return {}
    mid = (bid_px + ask_px) / 2
    out: dict[str, float] = {"spread_bps": round((ask_px - bid_px) / mid * 1e4, 1)}
    if bid_q + ask_q > 0:
        out["top_imb"] = round(bid_q / (bid_q + ask_q), 3)
    for n in BANDS:
        bid_usd = sum(p * q * usd for p, q in bids if p >= mid * (1 - n / 100))
        ask_usd = sum(p * q * usd for p, q in asks if p <= mid * (1 + n / 100))
        out[f"bid_usd{n}"], out[f"ask_usd{n}"] = round(bid_usd), round(ask_usd)
        if bid_usd + ask_usd > 0:
            out[f"imb{n}"] = round(bid_usd / (bid_usd + ask_usd), 3)
    return out


def book_view(
    bids: Iterable[tuple[float, float]],
    asks: Iterable[tuple[float, float]],
    price: float,
    usd: float = 1.0,
) -> dict[str, float]:
    """USD within 2% each side, the biggest ask wall, and the share of repeated sizes.

    `ladder` is the share of near levels whose size appears more than once, a
    trace of bots stacking one size. `wall_pct` is absent when no ask is near,
    and `bid_ask` when the near asks hold nothing: absent is not zero. The rest is `depth_view`.
    """
    bids, asks = list(bids), list(asks)
    near_bids = [(p, q) for p, q in bids if p >= price * 0.98]
    near_asks = [(p, q) for p, q in asks if p <= price * 1.02]
    bid_usd = sum(p * q * usd for p, q in near_bids)
    ask_usd = sum(p * q * usd for p, q in near_asks)
    wall_price, wall_usd = 0.0, 0.0
    for p, q in near_asks:
        if p * q * usd > wall_usd:
            wall_price, wall_usd = p, p * q * usd
    sizes = [q for _, q in near_bids + near_asks]
    seen = Counter(sizes)
    out: dict[str, float] = {
        "bid_usd_2pct": round(bid_usd),
        "ask_usd_2pct": round(ask_usd),
        "wall_usd": round(wall_usd),
        "ladder": round(sum(1 for q in sizes if seen[q] > 1) / len(sizes), 2) if sizes else 0.0,
    }
    if wall_usd:
        out["wall_pct"] = round((wall_price / price - 1) * 100, 2)
    if ask_usd > 0:
        out["bid_ask"] = round(bid_usd / ask_usd, 3)
    return out | depth_view(bids, asks, usd)


def live(clock: Any) -> bool:
    """Whether a snapshot can be asked for: a backtest has no venue to answer."""
    return isinstance(clock, LiveClock)


def levels(deltas: OrderBookDeltas) -> tuple[list, list]:
    """A snapshot's `(price, size)` bids and asks."""
    bids, asks = [], []
    for d in deltas.deltas:
        if d.action == BookAction.CLEAR:
            continue
        level = (float(d.order.price), float(d.order.size))
        (bids if d.order.side == OrderSide.BUY else asks).append(level)
    return bids, asks


class BookPost:
    """One entry's snapshot, asked for after its order went out, and its signal post.

    The post waits up to `POST_WAIT`; the readings are noted on `entry` inside `RECORD_WAIT`,
    or `book=absent`. One entry at a time: a desk holds one trade."""

    def __init__(self, strategy: Any, rule: str, depth: int = 200) -> None:
        self.s, self.rule, self.depth = strategy, rule, depth
        self.entry, self.price, self.build = "", 0.0, None

    def ask(
        self, instrument_id: Any, price: float, entry: str, build: Callable[[dict | None], dict]
    ) -> None:
        if not live(self.s.clock):
            sig.publish(self.s, build(None))
            return
        self.entry, self.price, self.build = entry, price, build
        self.s.request_order_book_snapshot(instrument_id, limit=self.depth)
        now = self.s.clock.utc_now()
        waits = (("post", POST_WAIT, self._post), ("note", RECORD_WAIT, self._note))
        for what, wait, then in waits:
            self.s.clock.set_time_alert(
                name=f"{self.rule}-book-{what}-{entry}",
                alert_time=now + wait,
                callback=lambda _event, then=then, entry=entry: then(entry, None),
            )

    def take(self, data: Any) -> None:
        """`on_historical_data`: a snapshot for the entry waiting, if one is."""
        if isinstance(data, OrderBookDeltas) and self.entry:
            entry = self.entry
            usd = _spot.usd_per(self.s, self.s.instrument)
            book = book_view(*levels(data), self.price, usd or 1.0)
            if usd is None:
                book = {k: v for k, v in book.items() if "usd" not in k}
            self._post(entry, book)
            self._note(entry, book)

    def flush(self) -> None:
        """`on_stop`: a post still waiting goes out without its book."""
        self._post(self.entry, None)

    def _post(self, entry: str, book: dict | None) -> None:
        if self.build is not None and entry == self.entry:
            build, self.build = self.build, None
            sig.publish(self.s, build(book))

    def _note(self, entry: str, book: dict | None) -> None:
        if entry and entry == self.entry:
            self.entry = ""
            readings = book or {"book": "absent"}
            refusal(self.s, rule=self.rule, why="entry_book", side=1, entry=entry, **readings)
