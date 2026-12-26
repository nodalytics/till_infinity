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
from .envelope import Envelope
from .guard import Guard


def opening_risk(cache, position) -> float | None:
    """Money between the entry and the position's first stop, times size; None with no stop."""
    instrument = cache.instrument(position.instrument_id)
    for order in cache.orders_open(instrument_id=position.instrument_id):
        if not order.is_reduce_only or order.order_type.name != "STOP_MARKET":
            continue
        if cache.position_id(order.client_order_id) != position.id:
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

    `indicators.momentum.Cusum` with no event threshold, retyped because `risk` may not
    import `indicators`; `tests/test_basket_momentum.py` pins the two together."""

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
    #: Subscribed only once a position on one is open: the deployed instruments no desk
    #: trades. Each costs a quote stream, and an MT5 one a poll every 0.25s, for nothing
    #: until something holds it.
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
        #: Positions this has **asked** to be closed, which is not the same as
        #: positions that came off. It can only publish - see `_close` - so the
        #: close itself belongs to the owning strategy, and the owner's
        #: `(exit):basket` tally is where the two numbers can be compared.
        #:
        #: Worth the distinction, and **the gap is still open**: nothing
        #: subscribes to the request today, so this counts a close it asked
        #: for and did not cause. It once logged "closing all N position(s)",
        #: counted them here, and closed none of them.
        self.closed = 0
        self.failed = 0
        self.looks = 0
        #: Positions skipped on the last look for never having quoted. State
        #: and not only a log line, because a log line cannot be asserted on -
        #: `Logger.warning` is read-only, the same constraint as `cache`.
        self.unpriced = 0
        self.momentum = Momentum()
        #: The open book's best net in book sigmas since it was last empty.
        self.peak_sigma = 0.0

    def on_start(self) -> None:
        self._quoted: set[str] = set(self._cfg.instruments)
        for name in self._cfg.instruments:
            self.subscribe_quote_ticks(InstrumentId.from_str(name))
        if self._cfg.watched:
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
        """Quotes for every watched instrument with an open position, from the first."""
        for position in self.cache.positions_open():
            name = str(position.instrument_id)
            if name in self._cfg.watched and name not in self._quoted:
                self._quoted.add(name)
                self.subscribe_quote_ticks(position.instrument_id)

    def _look(self, event: object = None) -> None:  # noqa: ARG002
        """One look at the whole book, from the cache.

        `event` is the timer's, and unused: this reads the book rather than the
        tick that woke it. Kept in the signature because that is what Nautilus
        calls the callback with.
        """
        positions = self.cache.positions_open()
        self.judge(
            positions,
            self._last_price,
            sigma=book_sigma(self.cache, positions),
            risk_of=lambda p: opening_risk(self.cache, p),
            momentum_of=lambda i: self.momentum.pressure(self.cache, i),
        )

    def _last_price(self, instrument_id: object) -> object | None:
        """The last quoted mid, else the last trade, else the newest bar's close; None if
        the instrument has none. Deriv publishes no quotes for an underlying, only
        trades and bars, so a quote-only pricer left every Deriv position unpriced."""
        quote = self.cache.quote_tick(instrument_id)
        if quote is not None:
            return quote.extract_price(PriceType.MID)
        trade = self.cache.trade_tick(instrument_id)
        if trade is not None:
            return trade.price
        bars = [self.cache.bar(t) for t in self.cache.bar_types(instrument_id=instrument_id)]
        bars = [b for b in bars if b is not None]
        return max(bars, key=lambda b: b.ts_event).close if bars else None

    def judge(
        self,
        positions: list,
        price_of: Callable[[object], object | None],
        sigma: float = 0.0,
        risk_of: Callable[[object], float | None] | None = None,
        momentum_of: Callable[[object], float | None] | None = None,
    ) -> None:
        """Decide on a book and act. **Takes the positions, does not read them.**

        `Actor.cache` is read-only - the same constraint that made the news
        venue's `read_rows` a module function and had `_sweep` take the time
        rather than read `self._clock`. So the decision is a method over a list
        and a pricer, which makes it testable without a kernel, and `_look` is
        the two lines that fetch.

        **`price_of` is required and is not `avg_px_open`.** The first version
        of this priced every position at its own opening price, which makes
        `unrealized_pnl` zero by definition and the basket stop unreachable - a
        rule that is configured, correct and inert, which is the exact shape
        `research/inert.md` catalogues. A position that has not quoted yet is
        skipped rather than counted at zero, because zero is a number and
        "unknown" is not.
        """
        self.looks += 1
        if not positions:
            self.peak_sigma = 0.0
            return
        rows: list[tuple[float, float | None]] = []
        readings: list[tuple[int, float, float]] = []
        self.unpriced = 0
        for position in positions:
            price = price_of(position.instrument_id)
            if price is None:
                self.unpriced += 1
                continue
            pnl = float(position.unrealized_pnl(price) or 0.0)
            risk = risk_of(position) if risk_of else None
            rows.append((pnl, risk))
            push = momentum_of(position.instrument_id) if momentum_of else None
            if push is not None:
                readings.append((1 if position.is_long else -1, push, risk or 1.0))
        net = sum(pnl for pnl, _ in rows)
        if self.unpriced:
            # Said out loud: a book judged on part of itself is a book judged
            # on the wrong number, and the share that is missing is the thing
            # a reader needs to know.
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
        # Named before anything is closed. See the module docstring.
        self.log.warning(f"closing all {len(positions)} position(s) - {why}")
        for position in positions:
            try:
                self._close(position)
            except Exception as exc:
                self.failed += 1
                self.log.warning(f"could not close {position.id} for the basket: {exc}")
                continue
            self.closed += 1

    def _close(self, position: object) -> None:
        """Ask the position's own strategy to close it.

        **Published rather than submitted.** An Actor has no order factory and
        should not have one: it would be submitting under its own identity, and
        the position's `strategy_id` would then no longer name what opened and
        closed it - which is the whole property this carve-up was for. So the
        request goes on the message bus and the owning strategy acts on it.

        Through `utils.topics.publish`, which is `msgbus.publish` - the first
        version of this called `self.publish_data_dict`, **which is not a
        Nautilus method**. It would have raised the first time a node ran, and
        the test passed because it stubbed the name rather than checking one
        existed.

        **And nothing is on the other end today.** `alerts` had one subscriber,
        the Telegram notifier, so this once published a close request that became
        a message and never an order: the log said "closing all N position(s)"
        and the counter agreed with it. Moving to `COMMANDS` stopped it being
        *mistaken* for a notification, but the subscriber that acted on it was
        the retired desk's exit mechanism and no component has replaced it, so
        the close still has to be made by the owning rule or by hand.
        `risk/holdings.py` records the same state and why `note()` carries every
        decision into the record regardless: the reading is auditable before the
        acting half is rebuilt. **Do not read this as a wired exit.**
        """
        topics.publish(
            self,
            # **`COMMANDS`, not `ALERTS`.** This asks a strategy to close a
            # position; it is not a finding for a person. They shared a topic
            # and spoke different payload languages on it, so each reader
            # silently dropped what the other wrote.
            topics.COMMANDS,
            {
                "shape": "basket.close",
                "position_id": str(position.id),
                "strategy_id": str(position.strategy_id),
                "instrument_id": str(position.instrument_id),
            },
        )

    def _equity(self) -> float:
        """The one balance the book has, or 0.0 when there is no account yet."""
        from nautilus_trader.model.identifiers import Venue

        from ..facts.accounts import equity_of

        return equity_of(self.portfolio.account(Venue(self._cfg.venue)))
