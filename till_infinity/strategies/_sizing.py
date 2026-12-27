"""A rule's own size, inside the allocation it was given.

**Position sizing is two decisions, and conflating them is how every rule ends
up sizing against the whole account.** `node/promotion.Allocation` answers the
first - how much of the portfolio this rule may use, by the rung it has
climbed, enforced as `max_notional_per_order` in Nautilus's own risk engine so
the cap applies where every order passes. This module answers the second: given
that allocation and this trade's stop, how many units.

The two constrain different things and neither implies the other. The
allocation is a cap on **exposure** - volume times price. A risk budget is a
cap on **loss if stopped** - volume times stop distance times what a tick is
worth. A rule can sit inside its notional cap and still risk ten times what it
intended by drawing a wide stop, and a tight stop can leave the notional cap
binding long before the risk budget does. Both have to hold.

**Why this matters more than it sounds.** Every rule ported onto the Nautilus
shape carried a flat `trade_size`, so `realised / risk_money` was not an R and
no measurement on a port was comparable with the live desk's numbers. A stop
that decides no size is a stop that only decides where to get out.

The arithmetic itself is `risk.sizing.lots`, unchanged and already measured -
including the part worth knowing before setting `floor_to_min`: on 2026-11-19 a
$5,999 account at the default 0.25% fraction refused **55 of 55** signals on
the three feeds with the widest stops, and the desk looked like a quiet market.

**Not an `ExecAlgorithm`, and the reason is in the signatures.** Nautilus has
one, and routing sizing through it is appealing for the argument
`Allocation.limits` makes - a rule applied where every order passes cannot be
missed by a new code path. It does not fit, on three counts:

* `ExecAlgorithm.on_order(self, order)` receives **one order that already has
  a quantity**, and `spawn_market(primary, quantity, ...)` splits a size
  rather than deciding one. By the time the algo sees the order, the number
  this module exists to compute has been chosen.
* It can `cancel_order` but cannot decline before submission. "This budget
  does not cover the minimum size" is a refusal roughly a third of the time on
  a small account, and there it would become submit-then-cancel: a round trip
  to the venue and a book entry for a trade the desk never wanted.
* An exec algo is shared across strategies by `exec_algorithm_id`, so reading
  one rule's allocation inside it inverts the dependency that
  `promotion.Allocation` is careful to keep one-way.

What *does* belong at that level is the exposure cap, and it is already there:
`Allocation.limits` produces `max_notional_per_order` for Nautilus's own risk
engine, applied to every order on every path. An exec algo's job is working an
order that has already been decided and sized - slicing, scheduling - and
sizing would still precede it. Nothing here needs one yet.

**Opt-in.** `risk_fraction` defaults to 0, which means "use the flat
`trade_size`", so nothing changes for a rule until someone sets a number.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..risk.sizing import Sizing, lots
from ..utils.pairs import HOME
from . import _spot


@dataclass(frozen=True, slots=True)
class Venue:
    """A Nautilus instrument, as the five things sizing asks of it.

    **An adapter and not a subclass, because `risk` must not learn Nautilus.**
    `risk.sizing.Sizable` is a structural protocol for exactly this reason, the
    same arrangement `risk.guard.Conditions` uses: the contract is named there
    and satisfied here, with neither file importing the other.

    **The units are Nautilus's, not MT5's, and that is the whole translation.**
    MT5 quotes a tick value per *lot* of 100,000 units; a Nautilus `Instrument`
    states `price_increment` and a `multiplier`, and its quantities are in
    units - `min_quantity` on EURUSD is 1000, not 0.01. So one unit's tick
    value is `price_increment * multiplier`, which makes `loss_per_lot` in
    `lots` come out as `stop_distance * multiplier` per unit. Getting this
    backwards is a position off by five orders of magnitude, which is why
    `tests/test_strategy_sizing.py` checks it against a hand-computed case at
    gold's scale as well as at FX's.
    """

    symbol: str
    tick_size: float
    tick_value: float
    volume_min: float
    volume_step: float
    volume_max: float

    @classmethod
    def of(cls, instrument: object) -> Venue:
        """Read a Nautilus instrument. Raises rather than guessing a default.

        A missing attribute here means the instrument type is one this has not
        been checked against, and a guessed tick value sizes a position wrong
        in silence - `lots` can refuse an unstated tick value, but not an
        invented one.
        """
        try:
            tick = float(instrument.price_increment)  # type: ignore[attr-defined]
            multiplier = float(getattr(instrument, "multiplier", 1) or 1)
            step = float(instrument.size_increment)  # type: ignore[attr-defined]
            low = float(instrument.min_quantity)  # type: ignore[attr-defined]
            high = getattr(instrument, "max_quantity", None)
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError(
                f"{instrument!r} does not state the fields sizing needs "
                f"(price_increment, size_increment, min_quantity): {exc}"
            ) from exc
        return cls(
            symbol=str(getattr(instrument, "id", "")),
            tick_size=tick,
            # One unit, one tick. See the class docstring on units.
            tick_value=tick * multiplier,
            volume_min=low,
            volume_step=step,
            volume_max=float(high) if high is not None else float("inf"),
        )

    def round_volume(self, volume: float) -> float:
        """Snap to the venue's grid, **downwards**.

        Down and not nearest, for the reason `SymbolSpec.round_volume` gives:
        a trade one step smaller than intended is a rounding error, one step
        larger is a breached limit.
        """
        if self.volume_step <= 0:
            return min(volume, self.volume_max)
        steps = int(volume / self.volume_step + 1e-9)
        snapped = steps * self.volume_step
        places = max(0, len(f"{self.volume_step:.8f}".rstrip("0").partition(".")[2]))
        return round(min(max(snapped, 0.0), self.volume_max), places)


def allocated(equity: float, share: float) -> float:
    """The capital a rule sizes against: its share of the account, not all of it.

    A thin function on purpose, so that the one multiplication the two layers
    meet at has a name, a docstring and a test. `share` comes from
    `node/promotion.Allocation.of(rung)` - 0.05 at the small rung, 1.0 at full,
    and **0.0 for a rung that may not trade**, which this passes straight
    through as a zero budget rather than treating as "unset".
    """
    return max(0.0, equity) * max(0.0, share)


def size(
    venue: Venue,
    *,
    equity: float,
    share: float,
    risk_fraction: float,
    stop_distance: float,
    max_risk_money: float = 0.0,
    floor_to_min: float = 0.0,
) -> Sizing:
    """Units to trade so that being stopped costs this rule's risk budget.

    `equity` is the account's, and `share` is this rule's allocation; the
    budget is `equity * share * risk_fraction`. Passing the account's equity
    with `share=1.0` is what every rule did implicitly before this existed, and
    is why a desk of seventeen rules could authorise seventeen times the risk
    one of them thought it was taking.

    Returns `risk.sizing.Sizing`, whose `reason` is non-empty when there is no
    size - no equity, a stop at the entry, a venue that states no tick value,
    or a budget that does not cover the minimum size. A refusal is a result
    here and not an exception, because "this trade cannot be sized" is an
    answer a rule has to be able to log and move past.
    """
    return lots(
        venue,
        equity=allocated(equity, share),
        risk_fraction=risk_fraction,
        stop_distance=stop_distance,
        max_risk_money=max_risk_money,
        floor_to_min=floor_to_min,
    )


# --------------------------------------------------------------- the strategy

#: The account currency to read equity in when the portfolio reports a mapping.
#:
#: **A single-currency assumption, stated rather than buried.** `Portfolio
#: .equity` answers a `Money` for a venue with one account currency and a dict
#: keyed by currency otherwise. Picking USD out of the dict is right for this
#: desk and wrong in general, and the alternative - converting - needs a rate
#: this layer has no business fetching.
ACCOUNT = "USD"


def equity_of(strategy: object, venue: object, currency: str = ACCOUNT) -> float:
    """The account equity at a venue, or 0.0 when there is none to read.

    **Here because it was in two rules and about to be in seven.** `bands` and
    `impulse` each carried this, five lines each, identical. Zero rather than a
    raise: "there is no
    equity" is an answer a rule logs and moves past, and a raise inside
    `on_bar` takes the desk down on a reconnect.
    """
    try:
        equity = strategy.portfolio.equity(venue)  # type: ignore[attr-defined]
    except (AttributeError, TypeError):
        return 0.0
    if isinstance(equity, dict):
        from nautilus_trader.model.objects import Currency

        equity = equity.get(Currency.from_str(currency))
    if equity is None:
        return 0.0
    try:
        return float(equity.as_double())
    except AttributeError:
        return float(equity)


def settled_equity(strategy: object, instrument: object) -> float:
    """`equity_of` in `ACCOUNT`, else in the instrument's settlement currency: a Bybit
    unified account reports USDT and no USD, so a linear perp read 0 and sized nothing."""
    venue = instrument.id.venue  # type: ignore[attr-defined]
    equity = equity_of(strategy, venue, ACCOUNT)
    settles = getattr(instrument, "settlement_currency", None)
    if equity > 0.0 or settles is None or settles.code == ACCOUNT:
        return equity
    return equity_of(strategy, venue, settles.code)


def quantity_for(strategy: object, stop_distance: float, price: float | None = None):
    """The `Quantity` this rule may trade for this stop, or `None`.

    Reads the rule's own config, so a rule's entry path is one call and the
    policy lives in one place:

    * `risk` at 0 means **use the flat `trade_size`** - the shape every port
      shipped with, so wiring this in changes nothing until a number is set.
    * `risk` above 0 sizes against `allocation * equity * risk`, and refuses
      rather than guessing when the venue states no tick value, the stop is at
      the entry, or the budget does not cover the minimum size.

    `None` and not a zero quantity, because a zero would submit an order the
    venue rejects, and the caller has to log a refusal either way.
    """
    from ._booking import budget

    cfg = strategy.config  # type: ignore[attr-defined]
    instrument = strategy.instrument  # type: ignore[attr-defined]
    risk, cap = budget(strategy)

    # On spot the size is cut to what `_spot.entry_share()` of the free quote balance buys
    # at `price` - the cached ask when the caller gives none.
    on_spot = _spot.spot(strategy, cfg.instrument_id)
    qty = _unconstrained(strategy, cfg, instrument, risk, cap, stop_distance, on_spot)
    if qty is None or not on_spot:
        return qty
    return _spot.affordable(strategy, qty, price)


def _unconstrained(
    strategy, cfg, instrument, risk: float, cap: float, stop_distance: float, on_spot: bool
):
    if risk <= 0.0:
        flat = float(getattr(cfg, "trade_size", 0) or 0)
        if flat <= 0.0:
            return None
        qty = instrument.make_qty(flat)
        return qty if qty.as_double() > 0 else None

    share = float(getattr(cfg, "allocation", 1) or 0)
    # On spot the account is the free quote balance: the coins it holds and the quote
    # already spent on them buy nothing. `cap` is in USD, the quote may not be.
    if on_spot:
        equity = _spot.free(strategy, cfg.instrument_id.venue, instrument.quote_currency) or 0.0
        if instrument.quote_currency.code != HOME:
            converted = _spot.in_quote(strategy, instrument, equity, cap)
            if converted is None:
                return None
            equity, cap = converted
    else:
        equity = settled_equity(strategy, instrument)
        settles = getattr(instrument, "settlement_currency", None)
        if equity <= 0.0 and settles is not None and settles.code not in (HOME, ACCOUNT):
            _spot.stand_aside(strategy, instrument, "quote_unfunded", f"no {settles.code} margin")
            return None
    out = size(
        Venue.of(instrument),
        equity=equity,
        share=share,
        risk_fraction=risk,
        stop_distance=stop_distance,
        max_risk_money=cap,
        floor_to_min=float(getattr(cfg, "floor_to_min", 0) or 0),
    )
    if out.reason or out.volume <= 0:
        strategy.log.info(  # type: ignore[attr-defined]
            f"no size for a {stop_distance:.5f} stop: {out.reason or 'zero volume'}"
        )
        return None
    qty = instrument.make_qty(out.volume)
    return qty if qty.as_double() > 0 else None
