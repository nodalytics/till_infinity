"""The order book near the price: recorded and shown at a signal, and read by `risk.bookguard`
as a cost and liquidity limit on the entry and during the trade."""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Callable, Iterable
from datetime import timedelta
from statistics import median
from typing import Any

from nautilus_trader.common.component import LiveClock
from nautilus_trader.model.data import OrderBookDeltas
from nautilus_trader.model.enums import BookAction, OrderSide

from ..risk import bookguard
from ..risk.bookguard import Verdict
from . import _spot
from ._record import readings, refusal

#: How long a signal's post waits for its snapshot, and how long its record does.
POST_WAIT = timedelta(seconds=3)
RECORD_WAIT = timedelta(seconds=20)

BANDS = (1, 2, 5)
#: Snapshot depths the Binance adapter sends, spot and USD-M; any other is an error and no book.
BINANCE_DEPTHS = (5, 10, 20, 50, 100, 500, 1000)
#: Bybit's snapshot cap: spot 200, linear 500. Past it the adapter clamps and warns each time.
BYBIT_MAX = {"spot": 200, "other": 500}


def invalid(bids: list[tuple[float, float]], asks: list[tuple[float, float]]) -> str:
    """Why the levels cannot be read against a mid, or ''."""
    if not bids:
        return "no_bids"
    if not asks:
        return "no_asks"
    return "crossed" if max(bids)[0] >= min(asks)[0] else ""


def depth_view(
    bids: list[tuple[float, float]], asks: list[tuple[float, float]], usd: float = 1.0
) -> dict[str, float]:
    """USD and the bid share within 1, 2 and 5% of the mid, the spread in bp, and the L1 share.
    `usd` is USD per unit of the quote, so a BTC pair's depth reads in dollars too.

    A share is bid / (bid + ask), in 0..1. Empty when a side is missing or the book is crossed.
    """
    if invalid(bids, asks):
        return {}
    bid_px, bid_q = max(bids)
    ask_px, ask_q = min(asks)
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


def _wall(
    levels: list[tuple[float, float]], mid: float, reach: float, usd: float, name: str
) -> dict[str, float]:
    """The biggest level within `reach` (%) of `mid`, its distance in % of the mid, and
    `<name>_range_seen`: how far the levels go, at most `reach`. Short of `reach`, the
    reading is blind past it, which is not the same as no wall there."""
    near = [(p, q) for p, q in levels if abs(p / mid - 1) * 100 <= reach]
    seen = max((abs(p / mid - 1) * 100 for p, _ in levels), default=0.0)
    out = {f"{name}_range_seen": round(min(seen, reach), 2)}
    if near:
        p, q = max(near, key=lambda level: level[0] * level[1])
        out[f"{name}_usd"], out[f"{name}_pct"] = round(p * q * usd), round((p / mid - 1) * 100, 2)
    return out


def book_view(
    bids: Iterable[tuple[float, float]],
    asks: Iterable[tuple[float, float]],
    usd: float = 1.0,
    *,
    wall_range: float = 12.0,
    wall_near: float = 1.0,
) -> dict[str, float]:
    """All around the mid `(best bid + best ask) / 2`: USD and each side's median level within
    2%, `ladder` (the share of near sizes seen twice), and each side's biggest level within
    `wall_range` % (`wall_*`, `bid_wall_*`) and within `wall_near` % (`near_wall_*`,
    `near_bid_wall_*`), then `depth_view`. Empty when `invalid`; `bid_ask` absent with no asks.
    """
    bids = [(p, q) for p, q in bids if p > 0 and q > 0]
    asks = [(p, q) for p, q in asks if p > 0 and q > 0]
    if invalid(bids, asks):
        return {}
    mid = (max(bids)[0] + min(asks)[0]) / 2
    near_bids = [(p, q) for p, q in bids if p >= mid * 0.98]
    near_asks = [(p, q) for p, q in asks if p <= mid * 1.02]
    bid_usd = sum(p * q * usd for p, q in near_bids)
    ask_usd = sum(p * q * usd for p, q in near_asks)
    sizes = [q for _, q in near_bids + near_asks]
    seen = Counter(sizes)
    out: dict[str, float] = {
        "bid_usd_2pct": round(bid_usd),
        "ask_usd_2pct": round(ask_usd),
        "ladder": round(sum(1 for q in sizes if seen[q] > 1) / len(sizes), 2) if sizes else 0.0,
    }
    for pre, side, levels_, near in (
        ("", "ask", asks, near_asks),
        ("bid_", "bid", bids, near_bids),
    ):
        out[f"{pre}wall_usd"] = 0
        out[f"{side}_median_usd"] = round(median(p * q * usd for p, q in near)) if near else 0
        out |= _wall(levels_, mid, wall_range, usd, f"{pre}wall")
        close = _wall(levels_, mid, wall_near, usd, f"near_{pre}wall")
        out |= {k: v for k, v in close.items() if not k.endswith("_range_seen")}
    if ask_usd > 0:
        out["bid_ask"] = round(bid_usd / ask_usd, 3)
    return out | depth_view(bids, asks, usd)


def snapshot_depth(instrument_id: Any, wanted: int) -> int:
    """`wanted`, or the nearest depth the venue's snapshot request accepts: the next one up on
    Binance, the cap on Bybit."""
    kind = _spot.kind(instrument_id)
    if kind == "bybit":
        spot = instrument_id.symbol.value.endswith("-SPOT")
        return min(wanted, BYBIT_MAX["spot" if spot else "other"])
    if kind == "binance":
        return next((d for d in BINANCE_DEPTHS if d >= wanted), BINANCE_DEPTHS[-1])
    return wanted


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


def read(strategy: Any, deltas: OrderBookDeltas, price: float | None = None) -> dict[str, float]:
    """`book_view` in USD, stamped `book_at` (s) and `book_mid`, and `book_vs_price_pct`, the
    mid against the signal's `price`. Empty, counted and logged when `invalid`; the USD keys are
    dropped when the quote has no USD rate."""
    bids, asks = levels(deltas)
    why = invalid(bids, asks)
    if why:
        count(strategy, f"book_invalid_{why}")
        strategy.log.warning(f"book {deltas.instrument_id} invalid: {why}, read as no book")
        return {}
    mid = (max(bids)[0] + min(asks)[0]) / 2
    instrument = strategy.cache.instrument(deltas.instrument_id)
    usd = _spot.usd_per(strategy, instrument) if instrument is not None else None
    x = bookguard.limits().wall_range, bookguard.exits().wall_near * 100
    book = book_view(bids, asks, usd or 1.0, wall_range=x[0], wall_near=x[1])
    if usd is None:
        book = {k: v for k, v in book.items() if "usd" not in k}
    out = book | {"book_at": round(strategy.clock.timestamp(), 3), "book_mid": mid}
    if price:
        out["book_vs_price_pct"] = round((mid / price - 1) * 100, 2)
    return out


def count(strategy: Any, key: str) -> None:
    counts = getattr(strategy, "counts", None)
    if counts is not None:
        counts[key] = counts.get(key, 0) + 1


def guard(
    strategy: Any,
    rule: str,
    reading: dict | None,
    instrument: Any,
    *,
    side: int,
    notional: float,
    stop_fraction: float,
    style: str,
) -> Verdict:
    """`risk.bookguard.book_guard` for an entry of `notional` in the quote; counted, logged and
    noted when it binds. A backtest has no venue to read a book from and is let through."""
    if not live(strategy.clock):
        return Verdict(notional)
    usd = _spot.usd_per(strategy, instrument) or 1.0
    floor = instrument.min_notional.as_double() * usd if instrument.min_notional else 0.0
    at = (reading or {}).get("book_at")
    age = strategy.clock.timestamp() - at if at is not None else None
    cfg = bookguard.limits()
    got = bookguard.book_guard(
        reading, side, notional * usd, stop_fraction, style, cfg, age_s=age, min_notional=floor
    )
    out = Verdict(got.notional / usd, got.reason, got.detail)
    if out.refused or out.detail:
        key = out.reason or "book_capped"
        count(strategy, key)
        shown = f"{key}: {out.detail}" + ("" if out.refused else f", sent {out.notional:.2f}")
        strategy.log.info(f"{rule} {instrument.id}: {shown}")
        spread = (reading or {}).get("spread_bps")
        refusal(strategy, rule=rule, why=key, side=side, symbol=str(instrument.id),
                detail=out.detail, spread_bps=spread, notional=round(notional, 2),
                sent=round(out.notional, 2))  # fmt: skip
    return out


def capped(verdict: Verdict, notional: float) -> float:
    """The share the depth cap left, or 0 when it did not bind: what the alert shows."""
    if verdict.refused or not verdict.detail:
        return 0.0
    return bookguard.scale(verdict, notional)


class Snapshots:
    """Snapshots asked for by instrument: one answer goes to every reader waiting on that
    instrument, and a reader still waiting after `RECORD_WAIT` gets None."""

    def __init__(self, strategy: Any, rule: str, depth: int = 200) -> None:
        self.s, self.rule, self.depth = strategy, rule, depth
        self.waiting: dict[str, dict[int, Callable[[dict | None], None]]] = {}
        self._next = 0

    def ask(self, instrument_id: Any, then: Callable[[dict | None], None]) -> None:
        if not live(self.s.clock):
            then(None)
            return
        key, token = str(instrument_id), self._next
        self._next += 1
        readers = self.waiting.setdefault(key, {})
        readers[token] = then
        if len(readers) == 1:
            depth = snapshot_depth(instrument_id, self.depth)
            self.s.request_order_book_snapshot(instrument_id, limit=depth)
        self.s.clock.set_time_alert(
            name=f"{self.rule}-book-{key}-{token}",
            alert_time=self.s.clock.utc_now() + RECORD_WAIT,
            callback=lambda _event: self._give(key, token),
        )

    def take(self, data: Any) -> bool:
        """`on_historical_data`: True when the snapshot answered a reader."""
        if not isinstance(data, OrderBookDeltas):
            return False
        readers = self.waiting.pop(str(data.instrument_id), None)
        if not readers:
            return False
        reading = read(self.s, data)
        for then in readers.values():
            then(reading)
        return True

    def _give(self, key: str, token: int) -> None:
        then = self.waiting.get(key, {}).pop(token, None)
        if then is not None:
            then(None)


class Watch:
    """A reading every `every_s` of each open trade, handed to `then(key, reading, history)`;
    a missed reading is None and breaks a streak. Kept for research as one `trade_book` note
    per trade an hour, and when it closes or the rule stops: at 60 s one note a minute per
    trade was 33,455 rows a day on two room desks."""

    def __init__(
        self,
        strategy: Any,
        rule: str,
        snapshots: Snapshots,
        held: Callable[[], dict[str, tuple[Any, str]]],
        then: Callable[[str, dict | None, deque], None],
        side: int = 1,
        tag: str = "",
    ) -> None:
        self.s, self.rule, self.snapshots = strategy, rule, snapshots
        self.held, self.then, self.side, self.tag = held, then, side, tag
        self.history: dict[str, deque] = {}
        self.unsaved: dict[str, tuple[str, list[dict | None]]] = {}

    def start(self) -> None:
        x = bookguard.exits()
        if x.mode == "off" or not live(self.s.clock):
            return
        self.s.clock.set_timer(
            name=f"{self.rule}-book-watch{self.tag}-{self.s.id}",
            interval=timedelta(seconds=x.every_s),
            callback=lambda _event: self.tick(),
        )

    def tick(self) -> None:
        held = self.held()
        for key in [k for k in self.history if k not in held]:
            del self.history[key]
        for key in [k for k in self.unsaved if k not in held]:
            self._save(key)
        for key, (instrument_id, trade) in held.items():
            self.snapshots.ask(
                instrument_id, lambda r, key=key, trade=trade: self._got(key, trade, r)
            )

    def _got(self, key: str, trade: str, reading: dict | None) -> None:
        if key not in self.held():
            return
        history = self.history.setdefault(key, deque(maxlen=32))
        history.append(reading or None)
        if self.unsaved.get(key, (trade,))[0] != trade:
            self._save(key)
        kept = self.unsaved.setdefault(key, (trade, []))[1]
        kept.append(reading or None)
        if len(kept) * bookguard.exits().every_s >= 3600:
            self._save(key)
        self.then(key, reading or None, history)

    def flush(self) -> None:
        """Note every trade's readings not yet noted; a rule calls it from `on_stop`."""
        for key in list(self.unsaved):
            self._save(key)

    def _save(self, key: str) -> None:
        trade, rows = self.unsaved.pop(key, ("", []))
        if rows:
            readings(self.s, rule=self.rule, side=self.side, symbol=key, trade=trade, rows=rows)


def fresh(strategy: Any, reading: dict | None) -> bool:
    """A reading young enough to act on, by `TRADING_BOOK_MAX_AGE_S`."""
    at = (reading or {}).get("book_at")
    return at is not None and strategy.clock.timestamp() - at <= bookguard.limits().max_age_s


def exit_rule(strategy: Any, rule: str, which: str, detail: str, side: int = 1) -> bool:
    """Count and note an exit rule that fired; True when `TRADING_BOOK_EXITS=on` lets it act."""
    acts = bookguard.exits().mode == "on"
    count(strategy, f"book_exit_would_{which}")
    if acts:
        count(strategy, f"book_exit_{which}")
    strategy.log.info(f"{rule}: book exit {which} {'acting' if acts else 'shadow'}: {detail}")
    refusal(strategy, rule=rule, why=f"book_exit_{which}", side=side, detail=detail, acted=acts)
    return acts
