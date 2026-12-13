"""Holds an option book's delta inside a band with market orders on one hedge instrument.

Owned by the rule that holds the legs, and writing its counts into the rule's own
`counts`. Stale greeks on any held leg, or a stale hedge quote, pause it: a break.
"""

from __future__ import annotations

from collections import Counter

from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.instruments import Instrument

from ._legs import BYBIT_PERP_TAKER, NS, Greeks, Leg, book_delta, book_greek, hedge_size, stale


class Hedger:
    """`band` is in underlying units; the stale limits are in seconds."""

    def __init__(
        self,
        strategy: object,
        hedge: Instrument,
        band: float,
        greeks_stale_seconds: float,
        feed_stale_seconds: float,
        counts: Counter[str],
    ) -> None:
        self._strategy = strategy
        self.hedge = hedge
        self.band = band
        self.greeks_stale_seconds = greeks_stale_seconds
        self.feed_stale_seconds = feed_stale_seconds
        self.counts = counts

    def check(
        self, legs: list[Leg], readings: dict[object, Greeks], quote: QuoteTick | None
    ) -> float:
        """Hedge if outside the band. Returns the signed size sent, 0.0 when none."""
        s = self._strategy
        now = s.clock.timestamp_ns()  # type: ignore[attr-defined]
        if not any(leg.quantity for leg in legs):
            return 0.0
        old = stale(legs, readings, now, self.greeks_stale_seconds)
        if old:
            self.counts["paused_greeks"] += 1
            s.log.warning(f"not hedging: greeks missing or stale on {old}")  # type: ignore[attr-defined]
            return 0.0
        if quote is None or now - quote.ts_event > self.feed_stale_seconds * NS:
            self.counts["paused_feed"] += 1
            s.log.warning(  # type: ignore[attr-defined]
                f"not hedging: no quote on {self.hedge.id} for {self.feed_stale_seconds}s"
            )
            return 0.0
        cache = s.cache  # type: ignore[attr-defined]
        if cache.orders_inflight(instrument_id=self.hedge.id) or cache.orders_open(
            instrument_id=self.hedge.id
        ):
            return 0.0
        held = float(s.portfolio.net_position(self.hedge.id))  # type: ignore[attr-defined]
        delta = book_delta(legs, readings, held)
        if delta is None:
            return 0.0
        size = hedge_size(delta, self.band, float(self.hedge.size_increment))
        if size == 0.0:
            self.counts["inside_band"] += 1
            return 0.0
        price = float(quote.ask_price if size > 0 else quote.bid_price)
        gamma, vega, theta = (book_greek(legs, readings, g) for g in ("gamma", "vega", "theta"))
        s.log.info(  # type: ignore[attr-defined]
            f"hedge {size:+} at ~{price} | delta {delta:+.3f} gamma {gamma:+.6f} "
            f"vega {vega:+.2f} theta {theta:+.2f} fee ~{abs(size) * price * BYBIT_PERP_TAKER:.2f}"
        )
        side = OrderSide.BUY if size > 0 else OrderSide.SELL
        order = s.order_factory.market(self.hedge.id, side, self.hedge.make_qty(abs(size)))  # type: ignore[attr-defined]
        s.submit_order(order)  # type: ignore[attr-defined]
        self.counts["hedged"] += 1
        return size
