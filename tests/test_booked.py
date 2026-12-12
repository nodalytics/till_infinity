"""Per-book risk: the arithmetic, and the fact that nothing consults it.

`quant-research/research/prod/specs/books-architecture.md` says where book risk
belongs and why nowhere else: on the one path an `Intent` acquires a volume,
because a refusal there is what the readouts are built on. An `ExecAlgorithm`
was the alternative and it has no `deny` at all.

**That path retired with the framework that held it, and nothing replaced it.**
`strategies/_sizing.py` does not reach `booked`, so `booked.breach` has no
caller anywhere in the package - every mention outside its own module is a
comment. This file used to go through the sizing path on purpose, and said why:

    A pure-function test of the arithmetic would pass on a cap nothing
    consulted, which is the failure mode this whole design is arranged
    against: "a book-risk gate that is configured, correct and inert".

**That is now the state.** Books are declared, their limits resolve, the gate
arithmetic is correct, and no trade is subject to any of it. These tests are
therefore pure-function tests of `breach` and `limits_of`, which is the weaker
thing the file warned about - kept because the arithmetic is worth protecting
while it waits for a caller, and because `facts/books.py` names this file twice
as the join that fails if the two modules disagree about what a book is.

Seven tests went with the sizing path. Three asserted that a booked desk sizes
to the same cent as an unbooked one, and two of those cannot be stated without
a sizing path that reads books. Four asserted per-book attribution of node-wide
positions, which `by_book` did and which has no implementation now - a per-book
cap needs it, so it is part of what wiring the gate back up has to restore.

Two tests per cap, refusing and admitting, as the house rule requires - "it
refuses 40%" is indistinguishable from "it refuses everything" without the
second one.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

import pytest
from nautilus_trader.model.currencies import EUR, USD
from nautilus_trader.model.identifiers import InstrumentId, StrategyId, Symbol, Venue
from nautilus_trader.model.instruments import CurrencyPair
from nautilus_trader.model.objects import Price, Quantity

from till_infinity.facts import books
from till_infinity.risk import booked, exposure, plans

VENUE = Venue("MT5")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    """No book unless a test names one, and no plan from the ambient process.

    `Settings.from_env` applies `TRADING_RISK_PLAN` now, so a developer with
    one exported would otherwise move every expected volume in this file.
    """
    for name in ("TRADING_BOOKS", "TRADING_RISK_PLAN", "TRADING_RISK_FRACTION"):
        monkeypatch.delenv(name, raising=False)


def pair(symbol: str = "EURUSD", *, digits: int = 5, step: float = 0.01) -> CurrencyPair:
    """One instrument in the shape the MT5 provider builds them.

    A real `CurrencyPair` and not a mock, because the fields read are
    Nautilus's own types and a mock would let this pass against an attribute
    the class does not have.
    """
    precision = max(0, len(f"{step:.10f}".rstrip("0").split(".")[-1]))
    return CurrencyPair(
        instrument_id=InstrumentId(Symbol(symbol), VENUE),
        raw_symbol=Symbol(symbol),
        base_currency=EUR,
        quote_currency=USD,
        price_precision=digits,
        size_precision=precision,
        price_increment=Price(10.0**-digits, digits),
        size_increment=Quantity(step, precision),
        lot_size=None,
        max_quantity=Quantity(100.0, precision),
        min_quantity=Quantity(step, precision),
        max_notional=None,
        min_notional=None,
        max_price=None,
        min_price=None,
        margin_init=Decimal("0"),
        margin_maint=Decimal("0"),
        maker_fee=Decimal("0"),
        taker_fee=Decimal("0"),
        ts_event=0,
        ts_init=0,
        info={"trade_contract_size": 100_000},
    )


@dataclass(frozen=True, slots=True)
class Held:
    """An open position as `by_book` reads one: an id, a quantity, a strategy."""

    instrument_id: InstrumentId
    signed_qty: float
    strategy_id: StrategyId


def held(symbol: str, quantity: float, strategy: str) -> Held:
    return Held(InstrumentId(Symbol(symbol), VENUE), quantity, StrategyId(strategy))


def declines(**kwargs: object) -> tuple[str, str]:
    """`booked.breach` over the defaults, so a test states only what it varies.

    `held` is the book's **own** open positions as `(feed, sign)` pairs, and the
    trade under consideration is not among them - the caller has already refused
    an instrument anybody holds, so a new position is always a new instrument.
    """
    return booked.breach(
        kwargs.pop("booked", None),  # type: ignore[arg-type]
        kwargs.pop("in_book", ()),  # type: ignore[arg-type]
        feed=str(kwargs.pop("feed", "eurusd")),
        sign=int(kwargs.pop("sign", 1)),  # type: ignore[call-overload]
    )


def book(name: str, **fields: object) -> books.Book:
    """A one-leaf book, so every test states only the limits it is about."""
    leaves = fields.pop("leaves", (("zones", "edge"),))
    return books.Book(name=name, leaves=leaves, **fields)  # type: ignore[arg-type]


def limits(**fields: object) -> booked.Limits:
    chosen: dict[str, object] = {
        "book": "one",
        "risk_fraction": 0.0025,
        "max_risk_money": 0.0,
        "max_positions": 0,
        "max_leg_positions": 0,
    }
    chosen.update(fields)
    return booked.Limits(**chosen)  # type: ignore[arg-type]


# ------------------------------------------------- the invariant that gates it


# **Three tests of the sizing arithmetic went with the sizing path.** They
# asserted that a desk in the `default` book takes the same volume, the same
# money at risk and the same features as a desk in no book - the cent-level
# half of the identity gate - and that a book's plan and its money ceiling each
# reach a volume. None can be stated without a sizing path that reads books,
# and restoring them is how the identity gate gets its other half back.


def test_an_unbooked_desk_resolves_to_no_limits_rather_than_the_deployments():
    """`None` and not a `Limits` that happens to agree.

    Two different states, and only the caller knows what to do with the
    difference. `sizes.size` branches on it, so "unbooked sizes exactly as
    before" is a path a reader can follow rather than an arithmetic
    coincidence that a later edit to `Limits` could break silently.
    """
    assert booked.limits_of("", risk_fraction=0.0025, max_risk_money=0.0) is None


# ------------------------------------------------------- where a number is from


def test_an_explicit_override_beats_the_books_own_plan(monkeypatch):
    """`limits` over `plan` over the deployment, in that order.

    A prop-firm book wants `aggressive` with one number changed, not a fourth
    plan - the argument `risk/plans.py` already makes for a deployment, one
    scope down.
    """
    monkeypatch.setitem(
        books.BOOKS,
        "hot",
        book("hot", plan="aggressive", limits=(("risk_fraction", 0.001),)),
    )
    found = booked.limits_of("hot", risk_fraction=0.0025, max_risk_money=0.0)
    assert found is not None
    assert found.risk_fraction == 0.001
    # The plan still supplies what the override is silent about.
    assert found.max_positions == plans.get("aggressive").max_positions == 6


def test_a_cap_a_book_is_silent_about_is_off_and_not_the_deployments(monkeypatch):
    """Silence means off for a cap, and the deployment's number for an input.

    A book inheriting `Guard`'s own `max_positions` would be a second gate
    that by construction never fires first, which is a cap that reads like a
    limit and is not one. `risk_fraction` cannot default to off - there is no
    such thing as sizing with no budget - so that one falls through.
    """
    monkeypatch.setitem(books.BOOKS, "plain", book("plain"))
    found = booked.limits_of("plain", risk_fraction=0.004, max_risk_money=12.0)
    assert found is not None
    assert found.max_positions == 0
    assert found.max_leg_positions == 0
    assert found.risk_fraction == 0.004
    assert found.max_risk_money == 12.0


# ------------------------------------------------------------ the position cap


def test_the_position_cap_refuses_when_the_book_is_full():
    """The refusal, naming the gate the readouts group on."""
    gate, detail = declines(
        booked=limits(max_positions=2),
        in_book=(("gbpusd", 1), ("audusd", -1)),
    )
    assert gate == booked.POSITIONS_GATE == "book-positions"
    assert "holds 2 of 2" in detail


def test_the_position_cap_admits_below_the_cap():
    """And the other half, or the cap above is indistinguishable from "always"."""
    assert declines(
        booked=limits(max_positions=3),
        in_book=(("gbpusd", 1), ("audusd", -1)),
    ) == ("", "")


def test_the_position_cap_counts_the_books_own_positions_only():
    """A book is not capped by what another book holds.

    `in_book` is the book's own set. Were the node-wide book passed here, two
    partitioned books would cap each other and the first one to fill would stop
    the second from trading at all.
    """
    everything = (("gbpusd", 1), ("audusd", -1))
    full, _ = declines(booked=limits(max_positions=2), in_book=everything)
    assert full == booked.POSITIONS_GATE
    assert declines(booked=limits(max_positions=2), in_book=everything[:1]) == ("", "")


# ----------------------------------------------------------------- the leg cap


def test_the_leg_cap_refuses_a_book_that_would_be_one_way_on_a_currency():
    """The 2026-11-10 failure, as a limit: every position long the same leg.

    Counted in positions and not in money, for `exposure.leg_vector`'s stated
    reason - a money weighting would let one large position on a cheap
    instrument set the direction of a whole book. The module docstring of
    `risk/booked.py` says why money at risk is not available here at all.
    """
    legs = exposure.leg_vector((("gbpusd", 1), ("audusd", 1), ("eurusd", 1)))
    assert legs.get("USD") == -3.0, "a leg cap on an unmapped feed would test nothing"

    gate, detail = declines(
        booked=limits(max_leg_positions=2),
        in_book=(("gbpusd", 1), ("audusd", 1)),
    )
    assert gate == booked.LEG_GATE == "book-leg"
    assert "USD" in detail
    assert "over 2" in detail


def test_the_leg_cap_admits_a_book_that_nets_out():
    """Net, not gross: two positions that offset are not a concentration.

    A short GBPUSD against a long AUDUSD leaves the dollar flat, so a long
    EURUSD takes it to one - inside a cap of two that the same three positions
    all one way would breach.
    """
    assert declines(
        booked=limits(max_leg_positions=2),
        in_book=(("gbpusd", -1), ("audusd", 1)),
    ) == ("", "")


def test_the_leg_cap_counts_the_trade_under_consideration():
    """The cap is on the book *after* the trade, or it admits its own breach.

    `exposure.would_be` makes the same point for the currency gate. A cap
    checked against what is already held would let the position that breaches
    it through and refuse the next one, which reads as the cap firing one trade
    late.
    """
    assert declines(booked=limits(max_leg_positions=2), in_book=()) == ("", "")
    assert declines(booked=limits(max_leg_positions=2), in_book=(("gbpusd", 1),)) == ("", "")
    gate, _ = declines(booked=limits(max_leg_positions=2), in_book=(("gbpusd", 1), ("audusd", 1)))
    assert gate == booked.LEG_GATE


def test_a_book_with_no_caps_costs_the_sizing_path_nothing():
    """Every cap off is the shipped state, so it has to be the cheap path too."""
    assert booked.breach(limits(), (("gbpusd", 1),) * 40, feed="eurusd", sign=1) == ("", "")
    assert booked.breach(None, (("gbpusd", 1),) * 40, feed="eurusd", sign=1) == ("", "")


# ---------------------------------------------------------- the two joins


def test_every_bookable_field_is_resolved_into_a_number():
    """The join that makes a limit real, in both directions.

    A name in `BOOKABLE` that `limits_of` does not resolve is a limit a book
    can set and nothing applies. A field of `Limits` that `BOOKABLE` does not
    name is a number resolved from an override no book is allowed to write.
    Both are silent, and the first is the one this repository has on record
    four times.
    """
    assert booked.bookable() == tuple(sorted(books.BOOKABLE))


def test_a_book_naming_a_limit_nothing_reads_raises_at_import():
    """The earliest refusal available, because a book is module-level data.

    A typo here would otherwise be a field set, printed and read by nothing -
    which looks from the outside exactly like a field that works.
    """
    with pytest.raises(ValueError, match="which no code reads"):
        books.Book(name="typo", leaves=(("zones", "edge"),), limits=(("risk_fraciton", 0.01),))


def test_an_unknown_plan_on_a_book_raises_rather_than_sizing_on_the_default(monkeypatch):
    """A book citing a plan that does not exist must not quietly size standard."""
    monkeypatch.setitem(books.BOOKS, "wrong", book("wrong", plan="nonesuch"))
    with pytest.raises(ValueError, match="unknown risk plan"):
        booked.limits_of("wrong", risk_fraction=0.0025, max_risk_money=0.0)


# --------------------------------------------------------------- attribution


# **Per-book attribution has no implementation.** Three tests here split
# node-wide positions into each book's own set, which is what `breach`'s `held`
# argument requires and what `by_book` did from the retired registry: a
# strategy id recovered its leaf, and a leaf named its book. A cap measured
# against the node-wide book instead would make two partitioned books cap each
# other, so this is not an optional part of wiring the gate back up.
#
# It cannot be rebuilt the same way. Attribution now travels on the order's own
# tags (`rule=bands`, read by `node/api/record.py`) rather than being parsed
# out of a strategy id, and `facts/books.book_of_rule` is the surviving half of
# the mapping. The missing half is positions to rules.


def test_two_books_claiming_one_rule_refuse_at_start_up(monkeypatch):
    """ "A book that cannot be attributed" is a failure even if all else works.

    Raised where a deployment is configured and not where the rule is met: the
    second would raise inside `Actor.on_bar`, which is the 2026-11-05 shape -
    an exception per bar, every handler alive, and not one proposal sized.
    """
    monkeypatch.setitem(books.BOOKS, "first", book("first", leaves=("zones",)))
    monkeypatch.setitem(books.BOOKS, "second", book("second", leaves=("zones", "bands")))
    monkeypatch.setenv("TRADING_BOOKS", "first second")
    with pytest.raises(ValueError, match="cannot be attributed"):
        books.named()


def test_two_books_can_no_longer_share_a_rule_at_all(monkeypatch):
    """**The migration inverted this, and the inversion is the claim.**

    A book was a set of `(rule, entry)` pairs, so `zones/edge` in one book and
    `zones/arrival` in another were two attributable things. A rule is one name
    now, so there is no finer grain to tell two claims on `zones` apart and the
    only safe answer is to refuse - which is the test above, and this is the
    half that says the refusal has no exception.

    It matters because the escape hatch is gone rather than merely unused: a
    deployment that wants two books over one rule has to split the rule.
    """
    monkeypatch.setitem(books.BOOKS, "one", book("one", leaves=("zones",)))
    monkeypatch.setitem(books.BOOKS, "two", book("two", leaves=("zones",)))
    monkeypatch.setenv("TRADING_BOOKS", "one two")
    with pytest.raises(ValueError, match="cannot be attributed"):
        books.named()

    monkeypatch.setitem(books.BOOKS, "two", book("two", leaves=("bands",)))
    assert books.named() == ("one", "two")
    assert books.book_of_rule("zones") == "one"
    assert books.book_of_rule("bands") == "two"
