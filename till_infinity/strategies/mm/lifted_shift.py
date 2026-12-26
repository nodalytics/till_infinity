"""A spread widened by how far the tape's whole distribution has moved, not its mean.

Drawing on "Generative Flows via Lifted Gaussian Transport" (Raffo, Santoro,
Panaretos, arXiv:2612.06580): trades as (sign, log size), lifted by Nystrom
features of a Gaussian kernel to Gaussians N(m, S), compared by squared W2
(mean term plus Bures term). The paper builds a sampler; this rule is the desk's.
"""

from __future__ import annotations

import math
from collections import Counter, deque
from datetime import timedelta
from decimal import Decimal
from typing import Any

import numpy as np
from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators.base import Indicator
from nautilus_trader.model.book import OrderBook
from nautilus_trader.model.data import OrderBookDeltas
from nautilus_trader.model.enums import AggressorSide, BookType, OrderSide
from nautilus_trader.model.events import OrderCanceled
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.trading.strategy import Strategy

from .._record import guarded
from ._quoting import MidVolatility, Quote, Quoter, close_on_stop, depth, fee_spread, on_grid, top

TIMER = "lifted_shift_quote"


class LiftedShiftConfig(StrategyConfig, frozen=True):
    """Distances are fractions of price; sizes are in the instrument's quantity units."""

    instrument_id: InstrumentId
    trade_size: Decimal
    #: Neither side quotes if a full fill there would take |position| past this.
    max_inventory: Decimal = Decimal("5")
    #: The half-spread floor, as a fraction of price (0.0002 = 2 bps).
    min_half_spread: float = 0.0002
    #: Dimensionless: half-spreads per sigma over one quote interval.
    vol_multiplier: float = 2.0
    #: Dimensionless: both halves are `1 + shift_widening * shift` times the base.
    #: Assumed. One hour of a perp tape read shift 0.027 at its 99th percentile
    #: (order-shuffled: 0.006), so 20 widens there by about half.
    shift_widening: float = 20.0
    #: Trades per window; the reading needs `3 * tape_window` to warm.
    tape_window: int = 200
    #: Nystrom landmarks, evenly spaced over all three windows; also set the bandwidth.
    landmarks: int = 24
    #: Dimensionless 0..1: at `max_inventory` the centre moves this many
    #: half-spreads against the position.
    inventory_skew: float = 0.5
    vol_window: int = 30
    vol_sample_seconds: float = 1.0
    quote_interval_seconds: int = 5
    book_depth: int = 10
    #: Maker fee per side, a fraction of price; as `flow_guard`'s, Bybit VIP 0 perpetual.
    maker_fee: float = 0.0002
    #: Added to `2 * maker_fee` to give the narrowest bid-to-ask distance, a fraction.
    fee_margin: float = 0.0
    #: Seconds without a book update before quotes are withdrawn: a break, not a widening.
    stale_book_seconds: float = 30.0
    close_positions_on_stop: bool = True


def _gram(x: np.ndarray, y: np.ndarray, bandwidth: float) -> np.ndarray:
    d2 = ((x[:, None, :] - y[None, :, :]) ** 2).sum(axis=2)
    return np.exp(-d2 / (2.0 * bandwidth * bandwidth))


def _psd_sqrt(a: np.ndarray) -> np.ndarray:
    w, v = np.linalg.eigh((a + a.T) / 2.0)
    return (v * np.sqrt(np.clip(w, 0.0, None))) @ v.T


def bandwidth(points: np.ndarray) -> float:
    """The median pairwise distance, or 1.0 when every point is the same."""
    d = np.sqrt(((points[:, None, :] - points[None, :, :]) ** 2).sum(axis=2))
    off = d[np.triu_indices(len(points), k=1)]
    off = off[off > 0.0]
    return float(np.median(off)) if off.size else 1.0


def features(landmarks: np.ndarray, bw: float) -> Any:
    """Nystrom map `K_LL^(-1/2) k_L(x)`; a rank-deficient `K_LL` is pseudo-inverted."""
    w, v = np.linalg.eigh(_gram(landmarks, landmarks, bw))
    keep = w > 1e-10 * w.max()
    root = (v[:, keep] / np.sqrt(w[keep])) @ v[:, keep].T
    return lambda x: _gram(x, landmarks, bw) @ root


def lifted_w2(a: np.ndarray, b: np.ndarray, phi: Any) -> float:
    """Squared W2 between the Gaussian lifts of two samples, 0..4.

    `|m_a - m_b|^2 + tr S_a + tr S_b - 2 tr (S_a^1/2 S_b S_a^1/2)^1/2`, with every
    feature norm at most 1. It is at most 2 where feature inner products are
    non-negative, as the full kernel's are; Nystrom's need not be.
    """
    fa, fb = phi(a), phi(b)
    ma, mb = fa.mean(axis=0), fb.mean(axis=0)
    sa, sb = np.cov(fa, rowvar=False, bias=True), np.cov(fb, rowvar=False, bias=True)
    sa, sb = np.atleast_2d(sa), np.atleast_2d(sb)
    root = _psd_sqrt(sa)
    cross = np.sqrt(np.clip(np.linalg.eigvalsh(root @ sb @ root), 0.0, None)).sum()
    return max(float(((ma - mb) ** 2).sum() + np.trace(sa) + np.trace(sb) - 2.0 * cross), 0.0)


class TapeShift(Indicator):
    """How far the last `window` trades' distribution sits from the `window` before, 0..1.

    Each trade is (sign, ln size), standardised over all three windows, which
    also supply the landmarks. The reading is half the lifted W2 of recent against
    previous, less half that of previous against older: equal windows, so the
    statistic's sampling bias nets out.
    """

    def __init__(self, window: int, landmarks: int) -> None:
        if window < 2:
            raise ValueError(f"window must be at least 2, got {window}")
        super().__init__([window, landmarks])
        self.window = window
        self.landmarks = landmarks
        self._tape: deque[tuple[float, float]] = deque(maxlen=3 * window)

    def update(self, sign: int, size: float) -> None:
        if size <= 0.0:
            return
        self._tape.append((float(sign), math.log(size)))
        self._set_has_inputs(True)
        if not self.initialized and len(self._tape) == self._tape.maxlen:
            self._set_initialized(True)

    def handle_trade_tick(self, tick: Any) -> None:
        if tick.aggressor_side == AggressorSide.BUYER:
            self.update(1, float(tick.size))
        elif tick.aggressor_side == AggressorSide.SELLER:
            self.update(-1, float(tick.size))

    def parts(self) -> tuple[float, float]:
        """(recent against previous, the same two windows earlier), each half a lifted W2."""
        if not self.initialized:
            return 0.0, 0.0
        tape = np.asarray(self._tape)
        spread = tape.std(axis=0)
        tape = (tape - tape.mean(axis=0)) / np.where(spread > 0.0, spread, 1.0)
        n = self.window
        older, previous, recent = tape[:n], tape[n : 2 * n], tape[2 * n :]
        picks = np.linspace(0, 3 * n - 1, min(self.landmarks, 3 * n)).round().astype(int)
        phi = features(tape[picks], bandwidth(tape[picks]))
        return lifted_w2(recent, previous, phi) / 2.0, lifted_w2(previous, older, phi) / 2.0

    def reading(self) -> float:
        now, before = self.parts()
        return min(max(now - before, 0.0), 1.0)

    def _reset(self) -> None:
        self._tape.clear()


def half_spread(variance: float, interval: float, shift: float, cfg: LiftedShiftConfig) -> float:
    """One half-spread for both sides, a fraction of price. `variance` per second."""
    base = max(cfg.min_half_spread, cfg.vol_multiplier * math.sqrt(variance * interval))
    return base * (1.0 + cfg.shift_widening * shift)


class LiftedShift(Strategy):
    """Widens both sides with volatility and with a distributional change in the tape."""

    def __init__(self, config: LiftedShiftConfig) -> None:
        super().__init__(config)
        self.instrument: Instrument | None = None
        self._book: OrderBook | None = None
        self._quoter: Quoter | None = None
        self.vol = MidVolatility(config.vol_window, config.vol_sample_seconds)
        self.tape = TapeShift(config.tape_window, config.landmarks)
        self.counts: Counter[str] = Counter()

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}; not quoting")
            self.stop()
            return
        self._book = OrderBook(self.instrument.id, book_type=BookType.L2_MBP)
        self._quoter = Quoter(
            self, self.instrument, self.config.trade_size, self.config.max_inventory
        )
        self.register_indicator_for_trade_ticks(self.instrument.id, self.tape)
        self.subscribe_trade_ticks(self.instrument.id)
        self.subscribe_order_book_deltas(
            self.instrument.id,
            book_type=BookType.L2_MBP,
            depth=depth(self.instrument.id, self.config.book_depth),
        )
        self.clock.set_timer(
            TIMER, timedelta(seconds=self.config.quote_interval_seconds), callback=self._on_timer
        )

    @guarded
    def on_order_book_deltas(self, deltas: OrderBookDeltas) -> None:
        if self._book is None:
            return
        self._book.apply_deltas(deltas)
        if self._quoter is not None:
            self._quoter.saw_book(deltas.ts_init)
        at = top(self._book)
        if at is not None:
            self.vol.update(deltas.ts_event, at.mid)

    @guarded
    def on_order_canceled(self, event: OrderCanceled) -> None:
        order = self.cache.order(event.client_order_id)
        if self._quoter is not None and order is not None:
            self._quoter.on_canceled(order.side)

    @guarded
    def _on_timer(self, _event: object) -> None:
        self.refresh()

    def _decline(self, key: str, why: str) -> None:
        self.counts[key] += 1
        self.log.info(f"not quoting: {why}")
        if self._quoter is not None:
            self._quoter.withdraw()

    def refresh(self) -> None:
        if self._book is None or self._quoter is None or self.instrument is None:
            return
        if self._quoter.stale(self.clock.timestamp_ns(), self.config.stale_book_seconds):
            self.counts["stale_book"] += 1
            self.log.warning(f"withdrawing: no book update in {self.config.stale_book_seconds}s")
            self._quoter.withdraw()
            return
        at = top(self._book)
        if at is None:
            self._decline("no_book", "the book is empty, one-sided or crossed")
            return
        variance = self.vol.variance
        if variance is None:
            self._decline("warming", f"variance warming, {self.vol.count}/{self.vol.window}")
            return
        cfg = self.config
        shift = self.tape.reading()
        half = half_spread(variance, cfg.quote_interval_seconds, shift, cfg)
        held = float(self._quoter.inventory() / cfg.max_inventory) if cfg.max_inventory else 0.0
        centre = at.mid * (1.0 - cfg.inventory_skew * half * held)
        quote = on_grid(
            Quote(centre - at.mid * half, centre + at.mid * half),
            float(self.instrument.price_increment),
            at,
            fee_spread(self._quoter.fee(cfg.maker_fee), cfg.fee_margin),
        )
        for side, key in ((OrderSide.BUY, "bid_at_limit"), (OrderSide.SELL, "ask_at_limit")):
            if not self._quoter.allowed(side):
                self.counts[key] += 1
        if shift > 0.0:
            self.counts["shift_widened"] += 1
        self.counts["quoted"] += 1
        self.log.info(
            f"quote {quote.bid} / {quote.ask} | mid {at.mid} sigma {math.sqrt(variance):.3g}/s^0.5 "
            f"shift {shift:.3f} ({'live' if self.tape.initialized else 'warming'}) "
            f"held {held:+.2f}"
        )
        self._quoter.place(quote)

    def on_stop(self) -> None:
        if TIMER in self.clock.timer_names:
            self.clock.cancel_timer(TIMER)
        self.cancel_all_orders(self.config.instrument_id)
        if self.config.close_positions_on_stop:
            close_on_stop(self, self.config.instrument_id)
