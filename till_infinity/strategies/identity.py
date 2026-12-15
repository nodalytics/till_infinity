"""The identity-arb rule as one Nautilus strategy: the hard case for the shape.

`zones_simple.py` showed a single-instrument rule fits in 123 lines. This is
the one that should not fit: `identity-arb` watches a **currency triangle**,
scores the gap between a cross and what its two USD legs imply, and trades the
cross alone. Three instruments, a staleness guard, and the traded leg is not
the one most bars arrive on.

Production is `class IdentityEdge(Identity, ManagedExit, EdgeEntry)` over
`WarmFromHistory` and the 1,557-line `Desk`, and it reaches a decision through
`warm_bar_types()`, a `_drain()`, a payload dict and a `decide()` that reads it
back out.

Nautilus subscribes to as many bar types as you ask for and dispatches them all
to `on_bar`, so the multi-instrument part costs a dict and a branch.

**The arithmetic is production's, down to two details that are easy to get
backwards and were checked against it rather than reasoned:**

* the z-score uses **only the residuals before the current one** - including a
  reading in its own mean and sd shrinks every z toward zero;
* the side is **`-sign(z)`**, because a rich cross closes by falling.

**No target, deliberately.** The production rule passes `target=0.0` and says
why: the residual measurement names neither a stop nor a target, the stop is
already the rule's own addition, and `a-martingale-cannot-pay` is this desk's
record of an invented target making a losing geometry read positive. So the
protection here is a stop and nothing else - which is also why this rule
cannot use `order_factory.bracket()`: it requires a `tp_price`. The stop goes
in **with the entry**, as one order list the venue turns into a single MT5
request, and this process tightens it from `on_bar`. See `_exit.py` for why
the venue cannot trail it.

What is still missing against production: sizing, session awareness,
the duty-cycle control. That is the list this exercise exists to
shorten, not to pretend is empty.
"""

from __future__ import annotations

import math
from collections import deque
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.facts.triangles import USD_LEG

from ._exit import Trailing, advance, submit_protected
from ._record import decision, guarded, refusal
from ._sizing import quantity_for


class IdentityConfig(StrategyConfig, frozen=True):
    """Production's `IdentityProfile` ClassVars, as typed fields."""

    instrument_id: InstrumentId
    bar_type: BarType
    first_leg: BarType
    second_leg: BarType
    trade_size: Decimal
    entry_z: float = 3.0
    window: int = 480
    stale_bars: int = 2
    stop_sigma: float = 3.0
    trail_sigma: float = 3.0

    #: This rule's share of the account, from `node/promotion.Allocation.of`:
    #: 0.05 at the small rung, 1.0 at full, 0.0 for a rung that may not trade.
    #: **Sizing reads this and not the balance.** Seventeen rules each sizing
    #: against the full account authorise seventeen times the risk any one of
    #: them thinks it is taking.
    allocation: float = 1.0

    #: Fraction of the allocation to risk per trade, against the stop. 0 would mean the
    #: flat `trade_size`, which the node sets to one unit of anything ($1 of EURUSD,
    #: $44,000 of R_75), so the default is the same 0.5% as `bands` and `zones`.
    risk: float = 0.005


class Identity(Strategy):
    """Trade the cross when it leaves what its two USD legs imply."""

    def __init__(self, config: IdentityConfig) -> None:
        super().__init__(config)
        self.resid: deque[float] = deque(maxlen=config.window)
        self.partners: dict[str, tuple[float, int]] = {}
        self.bars_seen = 0
        self.instrument = None
        #: The stop the venue holds, and where this process last put it.
        self._trailing = Trailing()

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        for bar_type in (self.config.bar_type, self.config.first_leg, self.config.second_leg):
            self.subscribe_bars(bar_type)

    @guarded
    def on_bar(self, bar: Bar) -> None:
        """One handler for three instruments; the bar says which it is."""
        # The stop is tightened before the bar is used for anything else, so a
        # signal that closes the position cannot cancel the stop this bar had
        # already earned.
        advance(self, self._trailing, float(bar.close))
        if bar.bar_type != self.config.bar_type:
            name = bar.bar_type.instrument_id.symbol.value.upper()[:6]
            self.partners[name] = (float(bar.close), self.bars_seen)
            return

        self.bars_seen += 1
        res = self.residual(
            self.config.instrument_id.symbol.value.upper()[:6],
            float(bar.close),
            self.partners,
            self.bars_seen,
            self.config.stale_bars,
        )
        if res is None:
            return
        # **Only the residuals before this one.** Appending first would put the
        # reading into its own mean and sd and shrink every z toward zero.
        past = list(self.resid)
        self.resid.append(res)
        if len(past) < self.config.window // 2:
            return
        mean = sum(past) / len(past)
        sd = math.sqrt(sum((v - mean) ** 2 for v in past) / len(past))
        if sd <= 0:
            return
        z = (res - mean) / sd
        if abs(z) < self.config.entry_z:
            return
        if self.cache.positions_open(instrument_id=self.config.instrument_id):
            return
        self._enter(-1 if z > 0 else 1, sd, float(bar.close))

    @staticmethod
    def residual(
        symbol: str,
        cross: float,
        partners: dict[str, tuple[float, int]],
        bars_seen: int,
        stale_bars: int,
    ) -> float | None:
        """`log(actual) - log(implied)`, or None if a leg is missing or stale.

        **A pure function of its arguments, with no `self` state**, because a
        sign error or a hole in the staleness guard does not raise - it trades
        the wrong way, or trades on a quote that has not moved, and both read
        as a working rule. Taking the inputs explicitly is what lets
        `tests/test_identity_simple.py` check it against a triangle built to be
        exactly consistent. `Actor.config` is not writable from Python either,
        so an instance-reading version could not have been tested at all.
        """
        base, quote = symbol[:3], symbol[3:6]
        first, second = USD_LEG.get(base), USD_LEG.get(quote)
        if not first or not second:
            return None
        legs = []
        for name, want in ((first, (base, "USD")), (second, ("USD", quote))):
            got = partners.get(name)
            if got is None:
                return None
            price, when = got
            if bars_seen - when > stale_bars:
                return None  # a partner that has not moved fakes a deviation
            rate = Identity.oriented(name, want, price)
            if rate is None or rate <= 0:
                return None
            legs.append(rate)
        implied = legs[0] * legs[1]
        if implied <= 0 or cross <= 0:
            return None
        return math.log(cross) - math.log(implied)

    @staticmethod
    def oriented(name: str, want: tuple[str, str], price: float) -> float | None:
        """`price` as units of `want[1]` per one `want[0]`, or None."""
        base, quote = name[:3], name[3:6]
        if (base, quote) == want:
            return price
        if (quote, base) == want and price > 0:
            return 1.0 / price
        return None

    def _enter(self, side: int, sd: float, price: float) -> None:
        """A market entry and a trailing stop. No target, as production has none."""
        reach = self.config.stop_sigma * sd * price
        qty = quantity_for(self, reach)
        if qty is None:
            refusal(self, rule="identity", why="unsized", side=side, sd=sd)
            return
        entry = self.order_factory.market(
            instrument_id=self.config.instrument_id,
            order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
            quantity=qty,
            tags=decision(
                self,
                rule="identity-arb",
                side=side,
                stop_distance=reach,
                stop_vol=float(self.config.stop_sigma),
                why="residual",
            ),
        )
        stop = price - side * reach
        # **One submission.** The venue sets `sl` on the entry request, so
        # the broker holds the stop from the moment it holds the order. The
        # trail is this process's job - see `_exit.py` for why it cannot be
        # the venue's.
        protect = submit_protected(self, entry=entry, side=side, qty=qty, stop=stop)
        if protect is None:
            return
        self._trailing.hold(
            order_id=protect.client_order_id,
            at=stop,
            offset=self.config.trail_sigma * sd * price,
            side=side,
        )
        self.log.info(f"identity {side:+d} at {price}, stop {stop:.5f} trailing {reach:.5f}")

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)
