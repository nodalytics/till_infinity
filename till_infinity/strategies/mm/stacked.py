"""Avellaneda-Stoikov with three optional layers: an OU fair value, a Hawkes
widening and a Kelly size, after "High-frequency trading in a limit order book",
"Spectra of some self-exciting and mutually exciting point processes" and
"A New Interpretation of Information Rate". Every layer off is
`avellaneda_stoikov` quote for quote; `quant-research` `research/docs/mm-stacked.md`.
"""

from __future__ import annotations

import math
from collections import Counter, deque
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Literal

import numpy as np
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.book import OrderBook
from nautilus_trader.model.data import OrderBookDeltas, TradeTick
from nautilus_trader.model.enums import AggressorSide, BookType, OrderSide
from nautilus_trader.model.events import OrderCanceled, OrderFilled
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.trading.strategy import Strategy

from .._record import guarded
from ._quoting import (
    MidVolatility,
    Quote,
    Quoter,
    close_on_stop,
    depth,
    fee_spread,
    lots,
    on_grid,
    top,
)

TIMER = "stacked_quote"


class StackedConfig(StrategyConfig, frozen=True):
    """Distances are fractions of price; sizes in the instrument's quantity units.

    The fields shared with `AvellanedaStoikovConfig` keep its defaults, so the
    two rules quote alike until a layer is switched on.
    """

    instrument_id: InstrumentId
    trade_size: Decimal
    max_inventory: Decimal = Decimal("5")
    gamma: float = 30.0
    k: float = 2000.0
    horizon_seconds: float = 300.0
    vol_window: int = 60
    vol_sample_seconds: float = 1.0
    quote_interval_seconds: int = 5
    book_depth: int = 10
    #: Bybit VIP 0 perpetual maker rate; see `avellaneda_stoikov`.
    maker_fee: float = 0.0002
    fee_margin: float = 0.0
    stale_book_seconds: float = 30.0
    close_positions_on_stop: bool = True
    #: "ou" centres AS on mid * exp((mu - x)(1 - e^(-theta h))), x the log mid, h the horizon.
    fair: Literal["mid", "ou"] = "mid"
    #: Closed buckets of `ou_sample_seconds`, each the bucket's last log mid.
    ou_window: int = 300
    ou_sample_seconds: float = 1.0
    #: "hawkes" multiplies the AS spread by `1 + kappa * max(0, lambda / mean_rate - 1)`.
    flow: Literal["none", "hawkes"] = "none"
    #: Kernel decay per second, fixed; `alpha` and `mu` come from the count dispersion.
    hawkes_beta: float = 1.0
    hawkes_bin_seconds: float = 5.0
    hawkes_bins: int = 120
    hawkes_kappa: float = 0.5
    #: The widening never exceeds this multiple of the AS spread.
    hawkes_cap: float = 3.0
    #: 0..1: the centre moves this share of the added half-width toward the side
    #: the chain is buying from. 0 widens symmetrically.
    hawkes_tilt: float = 0.0
    #: Size by `kelly_fraction * f*` of `kelly_capital` (quote currency) per unit of
    #: the mean losing round trip. Off quotes `trade_size`.
    kelly: bool = False
    kelly_fraction: float = 0.25
    kelly_capital: float = 10_000.0
    #: A fill's round trip is scored at the mid this many seconds later, less two maker fees.
    kelly_markout_seconds: float = 10.0
    kelly_window: int = 200
    #: The prior counts as this many round trips at `kelly_prior_p` and `kelly_prior_b`;
    #: 0.5 and 1.0 put f* at 0, so the size grows only on evidence.
    kelly_prior_n: float = 50.0
    kelly_prior_p: float = 0.5
    kelly_prior_b: float = 1.0
    #: The smallest quote, a share of `trade_size`: at zero the rule stops filling
    #: and its estimate of p can never recover.
    kelly_floor: float = 0.1


def quotes(
    mid: float,
    q: float,
    variance: float,
    gamma: float,
    k: float,
    horizon: float,
    *,
    lean: float = 0.0,
    widen: float = 1.0,
    tilt: float = 0.0,
) -> tuple[float, float]:
    """Bid and ask in price units. `lean` is log price added to the mid, `widen`
    multiplies the spread, `tilt` -1..+1 moves the centre by that share of the
    added half-width. At the defaults this is `avellaneda_stoikov.quotes` exactly."""
    risk = gamma * variance * horizon
    fair = mid * math.exp(lean)
    reservation = fair * (1.0 - q * risk)
    base = (risk + (2.0 / gamma) * math.log1p(gamma / k)) / 2.0
    half = base * widen
    centre = reservation + mid * (half - base) * tilt
    return centre - mid * half, centre + mid * half


@dataclass(frozen=True, slots=True)
class OuFit:
    """`theta` per second, `mu` a log price, `sigma` log price per root second."""

    theta: float
    mu: float
    sigma: float

    def lean(self, x: float, horizon: float) -> float:
        """The expected log move from `x` over `horizon` seconds; theta*(mu - x)*h when small."""
        if self.theta <= 0.0:
            return 0.0
        return (self.mu - x) * -math.expm1(-self.theta * horizon)


class OrnsteinUhlenbeck:
    """OLS of `dx` on `x` over the last `window` closed buckets of log mid.

    `b = e^(-theta d) - 1`, `mu = -a / b`. On a random walk b is still negative
    by about 5.5 / window (the Dickey-Fuller bias), so the lean is never exactly
    zero and only a matched no-lean arm can say whether it earns.
    """

    def __init__(self, window: int, sample_seconds: float) -> None:
        if window < 3:
            raise ValueError(f"window must be at least 3, got {window}")
        self.window = window
        self.sample_seconds = sample_seconds
        self._gap_ns = max(int(sample_seconds * 1e9), 1)
        self._bucket: int | None = None
        self._last = 0.0
        self._xs: deque[float] = deque(maxlen=window)

    def update(self, ts_ns: int, mid: float) -> None:
        if mid <= 0.0:
            return
        bucket = ts_ns // self._gap_ns
        if self._bucket is not None and bucket > self._bucket:
            # An unchanged book sends nothing, so a skipped bucket held the last mid.
            for _ in range(min(bucket - self._bucket, self.window)):
                self._xs.append(self._last)
        self._bucket = bucket
        self._last = math.log(mid)

    @property
    def count(self) -> int:
        return len(self._xs)

    def fit(self) -> OuFit | None:
        """None until `window` buckets have closed, or on a flat window."""
        if len(self._xs) < self.window:
            return None
        xs = np.fromiter(self._xs, dtype=float)
        x, dx = xs[:-1], np.diff(xs)
        centred = x - x.mean()
        ss = float(centred @ centred)
        if ss <= 0.0:
            return None
        b = float(centred @ dx) / ss
        a = float(dx.mean()) - b * float(x.mean())
        resid = float(np.std(dx - a - b * x))
        d = self.sample_seconds
        if b >= 0.0:
            return OuFit(0.0, xs[-1], resid / math.sqrt(d))
        theta = math.inf if b <= -1.0 else -math.log1p(b) / d
        decay = 1.0 if math.isinf(theta) else -math.expm1(-2.0 * theta * d)
        sigma = resid * math.sqrt(2.0 * theta / decay) if not math.isinf(theta) else math.inf
        return OuFit(theta, -a / b, sigma)


class HawkesIntensity:
    """A univariate exponential Hawkes on **unsigned** trade arrivals, beta fixed.

    `n = alpha / beta = 1 - 1 / sqrt(F)`, F the variance over mean of trade counts
    in closed bins of `bin_seconds` (the long-bin Fano factor); `mu = rate (1 - n)`.
    A short bin reads F low, a daily rate cycle reads it high.
    """

    def __init__(
        self, beta: float, bin_seconds: float, bins: int, max_branching: float = 0.95
    ) -> None:
        if bins < 2:
            raise ValueError(f"bins must be at least 2, got {bins}")
        self.beta = beta
        self.bin_seconds = bin_seconds
        self.bins = bins
        self.max_branching = max_branching
        self._bin_ns = max(int(bin_seconds * 1e9), 1)
        self._counts: deque[int] = deque(maxlen=bins)
        self._open: int | None = None
        self._open_count = 0
        self._last_ns: int | None = None
        self._excite = {1: 0.0, -1: 0.0, 0: 0.0}

    def _roll(self, ts_ns: int) -> None:
        bin_ = ts_ns // self._bin_ns
        if self._open is None:
            self._open = bin_
            return
        if bin_ > self._open:
            self._counts.append(self._open_count)
            for _ in range(min(bin_ - self._open - 1, self.bins)):
                self._counts.append(0)
            self._open, self._open_count = bin_, 0

    def _decay(self, ts_ns: int) -> None:
        if self._last_ns is not None and ts_ns > self._last_ns:
            factor = math.exp(-self.beta * (ts_ns - self._last_ns) / 1e9)
            for sign in self._excite:
                self._excite[sign] *= factor
        self._last_ns = ts_ns if self._last_ns is None else max(ts_ns, self._last_ns)

    def update(self, ts_ns: int, sign: int = 0) -> None:
        """One trade; `sign` +1 bought at the ask, -1 sold at the bid, 0 unknown."""
        self._roll(ts_ns)
        self._decay(ts_ns)
        self._open_count += 1
        self._excite[sign] += 1.0

    @property
    def initialized(self) -> bool:
        return len(self._counts) == self.bins

    def fit(self, now_ns: int) -> tuple[float, float, float] | None:
        """`(mu, alpha, rate)` per second, or None while warming or on an empty tape."""
        self._roll(now_ns)
        if not self.initialized:
            return None
        counts = np.fromiter(self._counts, dtype=float)
        mean = float(counts.mean())
        if mean <= 0.0:
            return None
        fano = float(counts.var(ddof=1)) / mean
        n = 0.0 if fano <= 1.0 else min(1.0 - 1.0 / math.sqrt(fano), self.max_branching)
        rate = mean / self.bin_seconds
        return rate * (1.0 - n), n * self.beta, rate

    def reading(self, now_ns: int) -> tuple[float, float] | None:
        """`(lambda / rate, chain sign -1..+1)` at `now_ns`, or None while warming."""
        fitted = self.fit(now_ns)
        if fitted is None:
            return None
        mu, alpha, rate = fitted
        self._decay(now_ns)
        excite = sum(self._excite.values())
        signed = self._excite[1] - self._excite[-1]
        chain = signed / excite if excite > 0.0 else 0.0
        return (mu + alpha * excite) / rate, chain


def widening(ratio: float, kappa: float, cap: float) -> float:
    """`1 + kappa * max(0, ratio - 1)`, at most `cap`: a quiet tape never narrows the spread."""
    return min(cap, 1.0 + kappa * max(0.0, ratio - 1.0))


def kelly(p: float, b: float) -> float:
    """`f* = (b p - q) / b`, floored at 0. `b` is mean win over mean loss."""
    if b <= 0.0:
        return 0.0
    return max(0.0, (b * p - (1.0 - p)) / b)


class KellyEstimate:
    """p and b from the rule's own scored fills, each shrunk toward a prior.

    **Kelly on a noisy p overbets**: growth falls off faster above f* than
    below, so an error in p costs more than its mirror. Hence a fraction, a
    prior worth `prior_n` round trips, and the cap at the inventory bound.
    """

    def __init__(
        self,
        window: int,
        markout_seconds: float,
        fee: float,
        prior_n: float,
        prior_p: float,
        prior_b: float,
    ) -> None:
        self._markout_ns = int(markout_seconds * 1e9)
        self._fee = fee
        self._prior = (prior_n, prior_p, prior_b)
        self._pending: deque[tuple[int, int, float]] = deque()
        self.outcomes: deque[float] = deque(maxlen=window)

    def on_fill(self, ts_ns: int, sign: int, price: float) -> None:
        self._pending.append((ts_ns + self._markout_ns, sign, price))

    def on_mid(self, ts_ns: int, mid: float) -> None:
        """Score every fill due by `ts_ns` at `mid`: `sign (mid - price) / price - 2 fee`."""
        while self._pending and self._pending[0][0] <= ts_ns:
            _, sign, price = self._pending.popleft()
            self.outcomes.append(sign * (mid - price) / price - 2.0 * self._fee)

    def estimate(self) -> tuple[float, float, float | None]:
        """`(p, b, mean loss)`; the loss a fraction of price, None until one is seen."""
        prior_n, prior_p, prior_b = self._prior
        wins = [r for r in self.outcomes if r > 0.0]
        losses = [-r for r in self.outcomes if r <= 0.0]
        n = len(self.outcomes)
        p = (len(wins) + prior_n * prior_p) / (n + prior_n) if n + prior_n > 0 else prior_p
        loss = sum(losses) / len(losses) if losses else None
        b = prior_b
        if wins and loss:
            raw = (sum(wins) / len(wins)) / loss
            b = (n * raw + prior_n * prior_b) / (n + prior_n)
        return p, b, loss


def kelly_size(
    f: float,
    capital: float,
    loss: float | None,
    mid: float,
    *,
    floor: Decimal,
    cap: Decimal,
) -> Decimal:
    """Quantity whose mean losing round trip costs `f * capital`, held in `[floor, cap]`."""
    if loss is None or loss <= 0.0 or mid <= 0.0 or f <= 0.0:
        return floor
    wanted = Decimal(str(f * capital / (loss * mid)))
    return max(floor, min(cap, wanted))


class Stacked(Strategy):
    """AS around a fair value, widened on a self-exciting tape, sized by fractional Kelly."""

    def __init__(self, config: StackedConfig) -> None:
        super().__init__(config)
        self.instrument: Instrument | None = None
        self._book: OrderBook | None = None
        self._quoter: Quoter | None = None
        self.vol = MidVolatility(config.vol_window, config.vol_sample_seconds)
        self.ou = OrnsteinUhlenbeck(config.ou_window, config.ou_sample_seconds)
        self.hawkes = HawkesIntensity(
            config.hawkes_beta, config.hawkes_bin_seconds, config.hawkes_bins
        )
        self.edge = KellyEstimate(
            config.kelly_window,
            config.kelly_markout_seconds,
            config.maker_fee,
            config.kelly_prior_n,
            config.kelly_prior_p,
            config.kelly_prior_b,
        )
        self.counts: Counter[str] = Counter()
        self.last: dict[str, float] = {}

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
        if self.config.flow == "hawkes":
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
            self.ou.update(deltas.ts_event, at.mid)
            self.edge.on_mid(deltas.ts_event, at.mid)

    @guarded
    def on_trade_tick(self, tick: TradeTick) -> None:
        sign = {AggressorSide.BUYER: 1, AggressorSide.SELLER: -1}.get(tick.aggressor_side, 0)
        self.hawkes.update(tick.ts_event, sign)

    @guarded
    def on_order_filled(self, event: OrderFilled) -> None:
        sign = 1 if event.order_side == OrderSide.BUY else -1
        self.edge.on_fill(event.ts_event, sign, float(event.last_px))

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

    def _lean(self, mid: float) -> float:
        if self.config.fair != "ou":
            return 0.0
        fit = self.ou.fit()
        if fit is None:
            self.counts["ou_warming"] += 1
            return 0.0
        self.last.update(ou_theta=fit.theta, ou_mu=fit.mu, ou_sigma=fit.sigma)
        return fit.lean(math.log(mid), self.config.horizon_seconds)

    def _flow(self, now_ns: int) -> tuple[float, float]:
        cfg = self.config
        if cfg.flow != "hawkes":
            return 1.0, 0.0
        reading = self.hawkes.reading(now_ns)
        if reading is None:
            self.counts["hawkes_warming"] += 1
            return 1.0, 0.0
        ratio, chain = reading
        widen = widening(ratio, cfg.hawkes_kappa, cfg.hawkes_cap)
        if widen > 1.0:
            self.counts["hawkes_widened"] += 1
        self.last.update(hawkes_ratio=ratio, hawkes_chain=chain)
        return widen, cfg.hawkes_tilt * chain

    def _size(self, mid: float) -> Decimal | None:
        cfg = self.config
        if not cfg.kelly or self.instrument is None:
            return None
        p, b, loss = self.edge.estimate()
        f = cfg.kelly_fraction * kelly(p, b)
        step = self.instrument.size_increment.as_decimal()
        floor = max(step, cfg.trade_size * Decimal(str(cfg.kelly_floor)))
        size = kelly_size(f, cfg.kelly_capital, loss, mid, floor=floor, cap=cfg.max_inventory)
        self.last.update(kelly_p=p, kelly_b=b, kelly_f=f)
        return max(step, (size // step) * step)

    def refresh(self) -> None:
        if self._book is None or self._quoter is None or self.instrument is None:
            return
        now = self.clock.timestamp_ns()
        if self._quoter.stale(now, self.config.stale_book_seconds):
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
        q = lots(self._quoter.inventory(), cfg.trade_size)
        lean = self._lean(at.mid)
        widen, tilt = self._flow(now)
        size = self._size(at.mid)
        bid, ask = quotes(
            at.mid,
            q,
            variance,
            cfg.gamma,
            cfg.k,
            cfg.horizon_seconds,
            lean=lean,
            widen=widen,
            tilt=tilt,
        )
        quote = on_grid(
            Quote(bid, ask),
            float(self.instrument.price_increment),
            at,
            fee_spread(self._quoter.fee(cfg.maker_fee), cfg.fee_margin),
        )
        for side, key in ((OrderSide.BUY, "bid_at_limit"), (OrderSide.SELL, "ask_at_limit")):
            if not self._quoter.allowed(side):
                self.counts[key] += 1
        self.counts["quoted"] += 1
        self.log.info(
            f"quote {quote.bid} / {quote.ask} size {size or cfg.trade_size} | mid {at.mid} "
            f"q {q:+.2f} sigma {math.sqrt(variance):.3g}/s^0.5 lean {lean:+.2e} "
            f"widen {widen:.2f} tilt {tilt:+.2f}"
        )
        self._quoter.place(quote, size)

    def on_stop(self) -> None:
        if TIMER in self.clock.timer_names:
            self.clock.cancel_timer(TIMER)
        self.cancel_all_orders(self.config.instrument_id)
        if self.config.close_positions_on_stop:
            close_on_stop(self, self.config.instrument_id)
