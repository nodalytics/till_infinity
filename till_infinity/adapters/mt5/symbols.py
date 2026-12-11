"""What MT5 says it will let us do with one instrument.

**This is `SymbolInfo`, which is why it is here.** Ten of the fifteen fields
are that terminal's and no other venue's: `digits` and `point` are its price
encoding, `stops_level` is `SYMBOL_TRADE_STOPS_LEVEL`, and the four `swap_*`
carry `SYMBOL_SWAP_MODE` with the two unit conventions this broker uses. A
desk that dropped MT5 would delete this file.

It was in `facts/models.py`, where every field a broker can reject an order
over sat in the layer that holds claims about *markets*. The move waited on one
thing: `risk/sizing.lots` took this class, so the whole of MT5's field list was
load-bearing for the arithmetic every rule sizes with. `risk.sizing.Sizable`
replaced that with the five members sizing actually reads - all of them
questions any venue answers - so nothing below the adapter depends on this
shape any more.

Every field here is a reason an order can be rejected after it has already
been decided, which is why they are fetched once at start-up rather than
discovered at the moment of firing. `volume_step` in particular: a size of
0.037 lots is a perfectly good answer from the sizing arithmetic and an
instant rejection from the terminal.

**`spec_of` came here on 2026-12-11**, from `strategies_old/sizes.py`. It
reads a Nautilus `Instrument` and fills this dataclass, so it is a translation
between a venue's field names and this one's - which is an adapter's job and
not a strategy's. `node/backtest.py` was the only caller outside that package
and it used nothing else from it, so the rest of `sizes.py` stayed behind with
the desk sizing policy it belongs to.

`feed_of` travelled with it because it is the other half of the same question
- which instrument is this, as this desk names it - and because its answer has
to match `StatespaceActor._payload`'s rather than `exposure._slug`'s. Its
docstring says why those two disagree.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument


@dataclass(frozen=True, slots=True)
class SymbolSpec:
    """What the broker will let us do with one instrument.

    Every field here is a reason an order can be rejected after it has already
    been decided, which is why they are fetched once at start-up rather than
    discovered at the moment of firing. `volume_step` in particular: a size of
    0.037 lots is a perfectly good answer from the sizing arithmetic and an
    instant rejection from the terminal.
    """

    symbol: str
    digits: int = 5
    point: float = 0.00001
    tick_size: float = 0.00001
    #: Money made by one lot moving one tick, in the account currency. The
    #: bridge between "how far is my stop" and "how much does it cost".
    tick_value: float = 1.0
    volume_min: float = 0.01
    volume_max: float = 100.0
    volume_step: float = 0.01
    contract_size: float = 0.0
    #: Minimum distance from price for a stop or target, in points. Zero means
    #: the broker did not say, not that anything goes.
    stops_level: float = 0.0
    tradable: bool = True
    #: The overnight financing the broker charges, as its symbol info states it: `swap_long` and
    #: `swap_short` in the unit `swap_mode` names (1 points, 5 annual interest % of the current
    #: price - the two this broker uses), and `swap_triple_day` the weekday the rollover is
    #: charged three times (MetaTrader's 0 Sunday .. 6 Saturday; 7, on the 24/7 synthetics, none).
    #: `swap_mode` -1 means the broker did not say. See `swap.py`, beside this file.
    swap_long: float = 0.0
    swap_short: float = 0.0
    swap_mode: int = -1
    swap_triple_day: int = 3

    @property
    def min_stop_distance(self) -> float:
        """`stops_level` as a price distance, which is how it gets compared."""
        return self.stops_level * self.point

    def round_volume(self, volume: float) -> float:
        """Snap to the broker's lot grid, **downwards**.

        Down rather than nearest, because rounding up is the one direction that
        can take a sized-to-the-limit position over the risk it was sized for.
        A trade one step smaller than intended is a rounding error; one step
        larger is a breached limit.
        """
        if self.volume_step <= 0:
            return volume
        steps = int(volume / self.volume_step + 1e-9)
        snapped = steps * self.volume_step
        # The step is a decimal like 0.01 that binary floats cannot hold, so
        # multiplying it back out leaves 0.30000000000000004. Terminals reject
        # that; the decimal places of the step itself are the right precision.
        places = max(0, len(f"{self.volume_step:.8f}".rstrip("0").partition(".")[2]))
        return round(min(max(snapped, 0.0), self.volume_max), places)

    def round_price(self, price: float) -> float:
        return round(price, self.digits)


UNTRADABLE_MODES = frozenset({0, 3})


def feed_of_symbol(symbol: str) -> str:
    """The same derivation, from a bare symbol string.

    Split out because the node has to ask the question before any instrument
    exists: `live._statespace` decides which bar types to fold from
    `desks.symbols()`, which are strings. Sharing the one function is the
    point - a second copy would be a third spelling of a feed name, and the
    docstring above is a record of what two spellings already cost.
    """
    return symbol.lower().replace("/", "")


def feed_of(instrument_id: InstrumentId) -> str:
    """The feed name this desk's rules key on, from Nautilus's identifier.

    Lower-cased with the separator dropped: `EUR/USD` and `EURUSD` both become
    `eurusd`.

    **Not `exposure._slug`, which would be the tidier answer and is the wrong
    one.** That function turns `Volatility 75 Index` into
    `volatility_75_index` and its docstring says that is how a feed is keyed,
    but the producer disagrees: `StatespaceActor._payload` keys a feed as
    `feeds.get(symbol, symbol.lower())`, so an unmapped symbol with spaces
    keeps them. Those two derivations disagree on exactly the instruments that
    have a space in the name, and this one matches the producer - which is the
    one that has to match, because `Counterfactual.observe` compares this
    against the feed on a published intent.

    They agree on every key in `exposure.LEGS`, all of which are already
    lower-case and alphanumeric, so the currency decomposition and the crowding
    multiplier read the same either way. The disagreement is real but it is
    only about the naming of instruments the legs table does not carry.
    """
    return feed_of_symbol(instrument_id.symbol.value)


#: How far a stated tick value may sit from everything the venue's own contract
#: size can account for before it is treated as a contradiction rather than a
#: conversion. Deliberately loose: the failure being caught is an
#: order-of-magnitude disagreement, and a tight band would refuse live
#: instruments over rounding or an asymmetric conversion.
CONTRADICTION = 2.0


def _stated(info: dict[str, Any], *names: str) -> float:
    """The first of `names` the venue gave a positive number for, else 0.0.

    Several names because MT5 states the same quantity under more than one
    key and the right one is not the obvious one - see `spec_of`.
    """
    for name in names:
        try:
            value = float(info.get(name) or 0.0)
        except (TypeError, ValueError):
            continue
        if value > 0.0:
            return value
    return 0.0


def _contradicts(stated: float, by_lot: float) -> bool:
    """Whether `stated` is a figure the contract size cannot account for.

    **Only ever asked where the instrument's profit currency is the account's**,
    so that `tick_size x contract_size` already *is* the value in the account
    currency and there is no conversion left to explain a gap. Asking it
    anywhere else refuses good instruments: USDJPY states 0.6308 against a
    `tick x contract` of 100 JPY, which is right, and this desk's `rate` reads
    1.0 because the account states no base currency - so a rate-based check
    would have refused a live pair.

    **NGAS, 2026-11-06:** tick 0.001 on a 10000 contract is 10.0, the stated
    loss value is 0.001, and `currency_profit` is USD - the account's own
    currency, so nothing can explain it. One field is wrong by 10,000 and
    `volume_max` is all that bounds the position. Refusing is the only honest
    answer.
    """
    if by_lot <= 0.0 or stated <= 0.0:
        return False
    return not 1.0 / CONTRADICTION <= stated / by_lot <= CONTRADICTION


def spec_of(
    instrument: Instrument, *, rate: float = 1.0, account_currency: Any = None
) -> SymbolSpec:
    """A Nautilus instrument as the spec `risk/sizing.lots` sizes against.

    `rate` converts the instrument's **quote** currency into the one the
    account is held in, and defaults to 1.0 because that is the common case:
    a dollar account trading dollar-quoted instruments. A caller that cannot
    get a rate should pass `0.0` rather than `1.0`, which leaves `tick_value`
    at zero and makes `lots` refuse with a reason instead of sizing against an
    invented conversion.

    **`trade_tick_value_loss` first, and the order matters.** MT5 states three
    tick values: `trade_tick_value_profit`, `trade_tick_value_loss`, and
    `trade_tick_value`, which equals the profit one. A risk budget is the cost
    of being *stopped*, so the loss figure is the one being inverted here. On
    almost every instrument the two agree; where they do not - a venue charging
    an asymmetric conversion on a non-account-currency instrument - taking the
    profit value sizes the position slightly too large, which is the direction
    nobody notices.

    **Only for FX is "already in the account currency" true.** Measured across
    all 23 live instruments on 2026-11-06 by comparing the stated value against
    `trade_tick_size x trade_contract_size`, which is the same quantity in the
    profit currency: the three non-USD FX pairs come back at exactly their FX
    rate, so MT5 converted them, while the seven CFDs whose profit currency is
    EUR, GBP, JPY, AUD or HKD come back at exactly 1.0, so theirs are not
    converted. `rate` is still not applied to a stated value, because the
    reading that says those CFDs are mis-sized is **not proven** - the other
    reading is that the broker settles them in the account currency and
    `currency_profit` names the underlying's. Converting on the wrong one sizes
    Japan 225 158x *larger*; leaving it sizes it 158x smaller, and only one of
    those can blow up an account. See `docs/venue.md`.

    **That ambiguity is now settled per instrument, by the broker.**
    `calc_tick_value` below is `order_calc_profit` over a known move - the
    arithmetic the terminal settles P&L with, answered in the account's
    currency - so where it is present it is preferred to the stated figure,
    and where it contradicts the stated figure by more than `CONTRADICTION`
    the instrument is refused rather than resized. `rate` is still never
    applied to a stated value.

    What *is* acted on is a stated value no contract size can explain at all -
    see `_contradicts`. `rate` is otherwise applied only to the figure derived
    from the contract size, which is in the quote currency by construction.
    """
    info: dict[str, Any] = dict(instrument.info or {})
    digits = int(instrument.price_precision)
    point = float(instrument.price_increment)
    # The venue's own tick, where it states one. `price_increment` is set to
    # `10**-digits` by the MT5 provider, and an instrument whose real tick is
    # coarser than that would pair a tick value with the wrong tick and be
    # mis-sized by the ratio between them.
    tick = _stated(info, "trade_tick_size") or point
    contract = _stated(info, "trade_contract_size") or float(instrument.multiplier) or 1.0
    stated = _stated(info, "trade_tick_value_loss", "trade_tick_value")
    # Derived only where the venue said nothing: one tick, on one unit of
    # quantity, converted into the account's currency. For spot crypto the
    # multiplier is 1 and quantity is in base units, so this is the tick
    # itself, which is the right answer for that convention too.
    value = stated if stated > 0.0 else tick * contract * max(0.0, rate)
    # **A stated value still has to be a value the contract size can explain.**
    # Three conditions, each of them load-bearing: the venue stated a contract
    # size of its own (so Binance, which states none, is unaffected), it stated
    # a tick value, and the instrument's profit currency is the account's - the
    # only case where `tick x contract` is comparable to the stated figure
    # without a conversion. Unknown account currency fails open.
    comparable = account_currency is not None and str(account_currency) == str(
        instrument.quote_currency
    )
    unexplained = (
        comparable
        and _stated(info, "trade_contract_size") > 0.0
        and _contradicts(stated, tick * contract)
    )

    # ──── the broker's own arithmetic, where it answered ────
    #
    # `calc_tick_value` is `order_calc_profit` over a known move divided by the
    # ticks in it: the account-currency value of one tick on one lot, from the
    # same function the broker settles P&L with. `adapters/mt5/providers.py`
    # asks once per instrument at load.
    #
    # **This is what the ambiguity above was waiting for.** The docstring says
    # it "needs a realised P&L observation, not another read" - and this is
    # neither. Nothing is inferred from a field whose unit is in question; the
    # broker is asked what a move is worth and answers in the account's
    # currency.
    #
    # It corrects a value and never multiplies one. A calculated figure the
    # stated one contradicts refuses instead of being adopted, because a 158x
    # gap means one of the two numbers means something nobody has confirmed,
    # and of the two possible mistakes only one can empty an account. Nor does
    # it overturn a refusal `tick x contract` already made: NGAS stays refused
    # whatever this says, because that gap is between two of the venue's own
    # fields and is not this reading's to settle.
    calculated = _stated(info, "calc_tick_value")
    if unexplained:
        value = 0.0
    elif calculated > 0.0:
        value = 0.0 if stated > 0.0 and _contradicts(stated, calculated) else calculated

    mode = info.get("trade_mode")
    return SymbolSpec(
        symbol=instrument.id.symbol.value,
        digits=digits,
        point=point,
        tick_size=tick,
        tick_value=value,
        volume_min=float(instrument.min_quantity or 0.0),
        volume_max=float(instrument.max_quantity or 0.0),
        volume_step=float(instrument.size_increment),
        contract_size=contract,
        stops_level=_stated(info, "trade_stops_level"),
        tradable=int(mode) not in UNTRADABLE_MODES if isinstance(mode, int | float) else True,
    )
