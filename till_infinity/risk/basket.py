"""The whole book, as one opinion. An Actor, because no strategy owns it.

**The account does not hold seventeen opinions, it holds one balance**, and
nothing in the per-trade machinery reads that. Each strategy's gates decide
whether to *open*, each position's stop decides its own leg, and a daily-loss
rule halts opening on realised loss - none of them can act on the floating
total across positions, which with several strategies running is the same
direction on the same instrument many times over.

## Why this is the one exit that is not a strategy's

Every other exit in `exits.py` is a component the opening strategy owns,
because an exit rule that could close another strategy's position is the magic
number bug wearing a new hat. This one is the exception that proves it: its
whole subject is *other strategies' positions*, so it cannot be any one
strategy's and must be an Actor with the book in view.

The split is the one the rest of the desk already follows: `guard.basket` holds
the policy and this holds the action.

**It is all or nothing, and the selective half is `monitor.py`.** This judges
one number - the book's net floating total - and the only action it has is to
close everything. Deciding *which* positions a cumulative view wants closed
needs the instrument-to-feed mapping that lives in a venue, which this
package may not import, so that policy is `risk/monitor.py` and its cache read
is `risk/holdings.py`. Neither reads the other's threshold: a second component
applying a basket stop would be a limit tuned in the place that is not applied.

**Its book is one venue's rules that carry a stop** (`BasketConfig.families`). Hedged
pairs and market-maker inventory hold no stop, so they have no sigma to be judged in,
and their own limits (`carry`'s margin rule, the makers' `LossLimit`) own them.

## Order matters when a close can fail part way through

The reason is logged **before** anything is closed, because a close that fails
half way leaves a book that no longer matches the reason it was judged on - and
the log is then the only record of what the whole book looked like.

And one leg refusing must not strand the rest: an index in its daily break
cannot be closed while the others still can, and leaving them open because of
it is the opposite of what was asked for. So each close is attempted
independently and a failure is counted rather than raised.
"""

from __future__ import annotations

from collections.abc import Callable
from statistics import median

from nautilus_trader.common.actor import Actor
from nautilus_trader.common.config import ActorConfig
from nautilus_trader.model.enums import PriceType
from nautilus_trader.model.identifiers import InstrumentId

from ..utils import topics
from ..utils.record import note
from .envelope import Envelope
from .guard import Guard

#: The rule families (strategy class names) whose positions carry a stop: the basket's
#: default scope. Hedged books and market makers hold no stop and own their own limits.
STOPPED_FAMILIES: tuple[str, ...] = ("Room", "NfiV2", "NfiV3", "NfiV6")


def family(position) -> str:
    """The rule a position belongs to: its strategy id up to the first `-`."""
    return str(position.strategy_id).partition("-")[0]


def opening_risk(cache, position) -> float | None:
    """Money between the entry and the position's stop, times size; None with no stop.

    Emulated stops count: spot venues hold every stop on the node, outside `orders_open`.
    A stop submitted without a position id matches by instrument and owner."""
    instrument = cache.instrument(position.instrument_id)
    owner = position.strategy_id
    found = [
        *cache.orders_open(instrument_id=position.instrument_id, strategy_id=owner),
        *cache.orders_emulated(instrument_id=position.instrument_id, strategy_id=owner),
    ]
    for order in found:
        if not order.is_reduce_only or order.order_type.name != "STOP_MARKET":
            continue
        if cache.position_id(order.client_order_id) not in (None, position.id):
            continue
        first = (order.init_event.options or {}).get("trigger_price") or order.trigger_price
        scale = float(instrument.multiplier) if instrument is not None else 1.0
        return abs(float(position.avg_px_open) - float(first)) * float(position.quantity) * scale
    return None


def book_sigma(cache, positions) -> float:
    """The book's one-sigma swing in money: the root sum of each position's opening risk.
    Assumes the positions move independently, so a correlated book swings more and the
    rule fires early. Positions with no stop add nothing."""
    risks = (opening_risk(cache, p) for p in positions)
    return sum(r * r for r in risks if r) ** 0.5


#: The cap's half-width in robust sigmas (1.4826 MAD) of the book's own R spread.
CAP_SPREADS = 2.0


def capped_net(rows: list[tuple[float, float | None]], spreads: float = CAP_SPREADS) -> float:
    """The book's P&L with each position's R held to median +- CAP_SPREADS robust sigmas of
    the book's R (never narrower than +-1R), so one outlier cannot cross a band alone.
    `rows` is `(pnl, opening_risk)`; a stopless position, or a book of under three, is uncapped."""
    rs = [pnl / risk for pnl, risk in rows if risk]
    if len(rs) < 3:
        return sum(pnl for pnl, _ in rows)
    mid = median(rs)
    half = max(1.0, spreads * 1.4826 * median(abs(r - mid) for r in rs))
    return sum(
        min(max(pnl / risk, mid - half), mid + half) * risk if risk else pnl for pnl, risk in rows
    )


def sigma_reason(net: float, sigma: float, take: float, stop: float) -> str:
    """Why the book should close on its sigma bands, or "" to leave it."""
    if sigma <= 0:
        return ""
    if stop > 0 and net <= -stop * sigma:
        return f"the open book is {net:.2f}, {-net / sigma:.1f} book sigmas of {sigma:.2f} down"
    if take > 0 and net >= take * sigma:
        return f"the open book is +{net:.2f}, {net / sigma:.1f} book sigmas of {sigma:.2f} up"
    return ""


def against(readings: list[tuple[int, float, float]]) -> float:
    """The book's momentum against itself, in volatility units: each position's
    `-side * pressure`, weighted by its opening risk. `readings` is `(side, pressure,
    weight)`; positive means the market is running against the book."""
    total = sum(w for _, _, w in readings)
    return sum(-side * p * w for side, p, w in readings) / total if total > 0 else 0.0


#: The half-life in bars of the bar-range average that is one volatility unit.
UNIT_SPAN = 20


class Momentum:
    """One CUSUM per bar type over the instrument's shortest cached bars, in bar ranges.

    A CUSUM with no event threshold; `tests/test_basket_momentum.py` pins its readings."""

    def __init__(self) -> None:
        #: bar type -> [last close, unit, up, down, last ts]
        self.state: dict[str, list[float]] = {}

    def pressure(self, cache, instrument_id) -> float | None:
        """The instrument's net CUSUM in volatility units, None before it has two bars."""
        types = list(cache.bar_types(instrument_id=instrument_id))
        if not types:
            return None
        bar_type = min(types, key=lambda t: t.spec.timedelta)
        s = self.state.setdefault(str(bar_type), [0.0, 0.0, 0.0, 0.0, -1.0])
        alpha = 1.0 - 0.5 ** (1.0 / UNIT_SPAN)
        for bar in reversed(cache.bars(bar_type)):
            if bar.ts_event <= s[4]:
                continue
            close, span = float(bar.close), float(bar.high) - float(bar.low)
            blended = span if s[1] <= 0 else (1 - alpha) * s[1] + alpha * span
            unit = blended if span > 0 else s[1]
            if s[4] >= 0 and unit > 0:
                change = (close - s[0]) / unit
                s[2], s[3] = max(0.0, s[2] + change), min(0.0, s[3] + change)
            s[0], s[1], s[4] = close, unit, bar.ts_event
        return s[2] + s[3] if s[4] >= 0 else None


def last_mark(cache, instrument_id: object) -> tuple[object, int] | None:
    """The last quoted mid, else the last trade, else the newest bar's close, with its
    `ts_event`; None if the instrument has none. Deriv publishes no quotes for an
    underlying, only trades and bars, so a quote-only pricer left every Deriv position unpriced."""
    quote = cache.quote_tick(instrument_id)
    if quote is not None:
        return quote.extract_price(PriceType.MID), int(quote.ts_event)
    trade = cache.trade_tick(instrument_id)
    if trade is not None:
        return trade.price, int(trade.ts_event)
    bars = [cache.bar(t) for t in cache.bar_types(instrument_id=instrument_id)]
    bars = [b for b in bars if b is not None]
    if not bars:
        return None
    newest = max(bars, key=lambda b: b.ts_event)
    return newest.close, int(newest.ts_event)


def ask_close(actor: object, position: object, why: str, gate: str) -> None:
    """Ask for the position to be closed, on `topics.COMMANDS`; `strategies/_sweep.py`
    submits the close and tags it with `why`. An Actor has no order factory, so the
    position's own `strategy_id` still names what opened it. `COMMANDS`, not `ALERTS`:
    this asks a strategy to act, and is no finding for a person."""
    topics.publish(
        actor,
        topics.COMMANDS,
        {
            "shape": "basket.close",
            "gate": gate,
            "why": why,
            "position_id": str(position.id),  # type: ignore[attr-defined]
            "strategy_id": str(position.strategy_id),  # type: ignore[attr-defined]
            "instrument_id": str(position.instrument_id),  # type: ignore[attr-defined]
        },
    )


class BasketConfig(ActorConfig, frozen=True):
    """How often to look at the book, and which venue's account to read."""

    venue: str
    #: The twenty-two limits, projected from `Settings` by whoever builds this.
    #: A frozen dataclass of primitives, so it crosses an `ImportableActorConfig`
    #: as JSON - checked, 593 bytes - and the backtest path configures the same
    #: numbers as the live one.
    envelope: Envelope
    #: Seconds between looks. The book's floating total moves with every
    #: quote, so this is a sampling choice: often enough to act, rarely
    #: enough that it is not re-deciding on noise.
    every_seconds: int = 10
    #: The instruments to subscribe quotes for, as `InstrumentId` strings.
    #: **`_last_price` reads the cache, which holds only what was asked for**,
    #: so an unsubscribed book reads unpriced however right the policy is.
    #: Projected by whoever builds this, since `node` knows the book and this
    #: layer may not import it. On MT5 each name costs one quote poller.
    instruments: tuple[str, ...] = ()
    #: Subscribed only while a position on one is open: the deployed instruments no desk
    #: trades. Each costs a quote stream, and an MT5 one a poll every 0.25s, for nothing
    #: until something holds it. A judged position outside both lists is quoted the same way.
    watched: tuple[str, ...] = ()
    #: Close the whole book once its floating total reaches this many book sigmas
    #: (`book_sigma`) in profit, or `stop_sigma` of them in loss. 0 is off.
    take_sigma: float = 0.0
    stop_sigma: float = 0.0
    #: The outlier cap's half-width in robust sigmas of the book's R; see `capped_net`.
    cap_spreads: float = CAP_SPREADS
    #: The momentum rule arms once the open book has been this many book sigmas up, and
    #: fires only while the book is still in profit: it protects a profit, and a book
    #: that has not won or has already given it back is left to its stops.
    momentum_arm_sigma: float = 1.0
    #: The rule families judged, as strategy class names; every other position is left out
    #: of both the net and the sigma. Projected from `TRADING_BASKET_RULES`.
    families: tuple[str, ...] = STOPPED_FAMILIES


class BasketExit(Actor):
    """Close every open position when the book as a whole says so."""

    def __init__(self, config: BasketConfig) -> None:
        super().__init__(config)
        self._cfg = config
        #: The policy, and the limits it reads, in one place. **Not a
        #: `Settings` beside it:** the `Envelope` is a frozen projection, so
        #: an actor holding both would have two homes for one number and
        #: tuning the wrong one would look exactly like tuning the right one.
        #: Nothing here needs the rest of the configuration.
        #:
        #: **Handed in rather than read** since 2026-12-11, which is what lets
        #: this actor live in `risk/` at all: `risk` is a leaf layer, so reading
        #: `Settings` here would make it import the layer above. The caller has
        #: the settings and projects them once.
        self.guard = Guard(config.envelope)
        #: Closes asked for, not closes filled: the Sweeper's fills are the other count.
        self.closed = 0
        self.failed = 0
        self.looks = 0
        #: Positions skipped on the last look for never having quoted. State
        #: and not only a log line, because a log line cannot be asserted on -
        #: `Logger.warning` is read-only, the same constraint as `cache`.
        self.unpriced = 0
        #: In-scope positions on the last look with no stop found, left out of net and sigma.
        self.stopless = 0
        self.trips = 0
        self.momentum = Momentum()
        #: The open book's best net in book sigmas since it was last empty.
        self.peak_sigma = 0.0

    def on_start(self) -> None:
        self._quoted: set[str] = set(self._cfg.instruments)
        for name in self._cfg.instruments:
            self.subscribe_quote_ticks(InstrumentId.from_str(name))
        self.msgbus.subscribe(topic="events.position.*", handler=self._held)
        self._held()
        self.clock.set_timer(
            name="basket",
            interval=self._interval(),
            callback=self._look,
        )
        self.log.info(f"watching the book every {self._cfg.every_seconds}s")

    def _interval(self):
        from datetime import timedelta

        return timedelta(seconds=self._cfg.every_seconds)

    def _held(self, event: object = None) -> None:  # noqa: ARG002
        """Quotes for every instrument a judged or watched position is open on, from its open
        to its close. `room` trades scanned coins outside `instruments`: unquoted, each read
        unpriced until its first managing bar closed, up to 15 minutes after entry."""
        held: set[str] = set()
        for position in self.cache.positions_open():
            name = str(position.instrument_id)
            judged = (
                position.instrument_id.venue.value == self._cfg.venue
                and family(position) in self._cfg.families
            )
            if not judged and name not in self._cfg.watched:
                continue
            held.add(name)
            if name not in self._quoted:
                self._quoted.add(name)
                self.subscribe_quote_ticks(position.instrument_id)
        for name in sorted(self._quoted - held - set(self._cfg.instruments)):
            self._quoted.discard(name)
            self.unsubscribe_quote_ticks(InstrumentId.from_str(name))

    def _look(self, event: object = None) -> None:  # noqa: ARG002
        """One look at the whole book, from the cache.

        `event` is the timer's, and unused: this reads the book rather than the
        tick that woke it. Kept in the signature because that is what Nautilus
        calls the callback with.
        """
        from nautilus_trader.model.identifiers import Venue

        positions = [
            p
            for p in self.cache.positions_open(venue=Venue(self._cfg.venue))
            if family(p) in self._cfg.families
        ]
        self.judge(
            positions,
            self._last_price,
            risk_of=lambda p: opening_risk(self.cache, p),
            momentum_of=lambda i: self.momentum.pressure(self.cache, i),
        )

    def _last_price(self, instrument_id: object) -> object | None:
        """The last price `last_mark` finds, without its time."""
        mark = last_mark(self.cache, instrument_id)
        return mark[0] if mark is not None else None

    def judge(
        self,
        positions: list,
        price_of: Callable[[object], object | None],
        risk_of: Callable[[object], float | None],
        momentum_of: Callable[[object], float | None] | None = None,
    ) -> None:
        """Decide on the positions handed in and act. `price_of` is a live price, never
        `avg_px_open`, at which every P&L is zero.

        Net and sigma sum the same rows: a position unpriced or with no stop enters neither,
        or its P&L is judged against a sigma it never added to."""
        self.looks += 1
        if not positions:
            self.peak_sigma = 0.0
            return
        rows: list[tuple[float, float | None]] = []
        readings: list[tuple[int, float, float]] = []
        self.unpriced = stopless = 0
        judged: list = []
        for position in positions:
            risk = risk_of(position)
            if not risk or risk <= 0:
                stopless += 1
                continue
            judged.append(position)
            price = price_of(position.instrument_id)
            if price is None:
                self.unpriced += 1
                continue
            pnl = float(position.unrealized_pnl(price) or 0.0)
            rows.append((pnl, risk))
            push = momentum_of(position.instrument_id) if momentum_of else None
            if push is not None:
                readings.append((1 if position.is_long else -1, push, risk))
        if stopless != self.stopless:
            self.log.warning(f"{stopless} of {len(positions)} position(s) have no stop: not judged")
        self.stopless = stopless
        net = sum(pnl for pnl, _ in rows)
        sigma = sum(risk * risk for _, risk in rows if risk) ** 0.5
        if self.unpriced:
            self.log.warning(
                f"{self.unpriced} of {len(positions)} position(s) have not quoted - "
                f"judging the book on the rest"
            )
        if sigma > 0:
            self.peak_sigma = max(self.peak_sigma, net / sigma)
        armed = self.peak_sigma >= self._cfg.momentum_arm_sigma and net > 0
        why = self.guard.basket(net, self._equity(), None, against(readings) if armed else 0.0)
        if not why:
            held = capped_net(rows, self._cfg.cap_spreads)
            why = sigma_reason(held, sigma, self._cfg.take_sigma, self._cfg.stop_sigma)
            if why and abs(held - net) > 0.005:
                why += f" with outliers capped (uncapped {net:+.2f})"
        if not why:
            return
        self.trips += 1
        # Named and recorded before anything is closed. See the module docstring.
        self.log.warning(f"closing {len(judged)} position(s) - {why}")
        note(
            self,
            kind="book",
            title=f"basket closes {len(judged)} position(s)",
            rationale=why,
            context={
                "rule": "basket",
                "net": round(net, 4),
                "sigma": round(sigma, 4),
                "trips": self.trips,
                "positions": [str(p.id) for p in judged],
                "owners": sorted({str(p.strategy_id) for p in judged}),
                "stopless": stopless,
                "unpriced": self.unpriced,
            },
        )
        for position in judged:
            try:
                self._close(position, why)
            except Exception as exc:
                self.failed += 1
                self.log.warning(f"could not close {position.id} for the basket: {exc}")
                continue
            self.closed += 1

    def _close(self, position: object, why: str = "") -> None:
        ask_close(self, position, why, gate="basket")

    def _equity(self) -> float:
        """The one balance the book has, or 0.0 when there is no account yet."""
        from nautilus_trader.model.identifiers import Venue

        from ..facts.accounts import equity_of

        return equity_of(self.portfolio.account(Venue(self._cfg.venue)))
