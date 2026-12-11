"""Per-book risk, on the one path a new code path cannot miss.

`quant-research/research/prod/specs/books-architecture.md` says where book risk
goes and why nowhere else: `desk._sized` -> `sizes.size`, because that is the
only way an `Intent` acquires a volume, and because a refusal there produces
the journalled `Refusal(gate=...)` row that `report.py` and `diagnostics.py`
are built on. An `ExecAlgorithm` was the alternative and it has no `deny` at
all.

So these tests go through `sizes.size` rather than calling `booked.breach`
directly wherever they can. A pure-function test of the arithmetic would pass
on a cap nothing consulted, which is the failure mode this whole design is
arranged against: *"a book-risk gate that is configured, correct and inert"*.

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
from till_infinity.facts.models import Intent, Refusal, Side
from till_infinity.node.config import Settings
from till_infinity.risk import booked, exposure, plans
from till_infinity.strategies_old import sizes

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


def buy(**fields: object) -> Intent:
    """A long EURUSD with a 22-point stop, which is 0.0022 of price.

    At a 0.00001 tick and a tick value of 1.0 the stop costs 220 a lot, so the
    default 0.25% of 10,000 buys 25/220 = 0.1136 lots and rounds down to 0.11.
    Chosen to divide cleanly, so an expected volume can be stated rather than
    recomputed by the assertion.
    """
    chosen: dict[str, object] = {
        "feed": "eurusd",
        "symbol": "EURUSD",
        "side": Side.BUY,
        "volume": 0.0,
        "entry": 1.1000,
        "stop": 1.0978,
        "target": 1.1044,
        "features": {"vol_bps": 10.0},
        "interval": "5m",
    }
    chosen.update(fields)
    return Intent(**chosen)  # type: ignore[arg-type]


def sized(**kwargs: object):
    """`sizes.size` over the defaults, so a test states only what it varies."""
    settings = kwargs.pop("settings", None) or Settings()
    intent = kwargs.pop("intent", None) or buy()
    return sizes.size(
        intent,
        spec=sizes.spec_of(pair(), rate=1.0),
        settings=settings,
        equity=float(kwargs.pop("equity", 10_000.0)),
        **kwargs,  # type: ignore[arg-type]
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


def test_the_default_book_sizes_identically_to_no_book_at_all():
    """**The cent-level half of the identity gate.**

    `tests/test_desks.py` pins the tags and the ids; this pins the arithmetic
    one layer down. `default` overrides nothing and names no plan, so a desk
    that belongs to it must take the same volume, the same `risk_money` and
    the same features as a desk that belongs to no book - or every number the
    journal divides by shifted the day books were switched on.

    The features matter as much as the volume: `report.py` and
    `diagnostics.py` read `size_*` marks off them, and a key that appeared
    only under a book would be a column that materialised on a deploy.
    """
    settings = Settings()
    bare = sized(settings=settings)
    booked_limits = booked.limits_of(
        "default",
        risk_fraction=settings.risk_fraction,
        max_risk_money=settings.max_risk_money,
    )
    with_book = sized(settings=settings, booked=booked_limits)

    assert not isinstance(bare, Refusal), "a vacuous identity test proves nothing"
    assert with_book.volume == bare.volume == pytest.approx(0.11)
    assert with_book.risk_money == bare.risk_money
    assert with_book.features == bare.features


def test_an_unbooked_desk_resolves_to_no_limits_rather_than_the_deployments():
    """`None` and not a `Limits` that happens to agree.

    Two different states, and only the caller knows what to do with the
    difference. `sizes.size` branches on it, so "unbooked sizes exactly as
    before" is a path a reader can follow rather than an arithmetic
    coincidence that a later edit to `Limits` could break silently.
    """
    assert booked.limits_of("", risk_fraction=0.0025, max_risk_money=0.0) is None


# ------------------------------------------------------- where a number is from


def test_a_books_plan_sets_its_size_and_the_deployments_fraction_does_not(monkeypatch):
    """A book citing a plan gets that plan's numbers, which is the whole point.

    **And it beats the environment**, which inverts `risk/plans.py`'s rule on
    purpose: there a plan is a floor and any `TRADING_*` that is set wins,
    because the environment is the operator being more specific than a bundle.
    A book is more specific still. If the deployment won here, a deployment
    that set `TRADING_RISK_FRACTION` at all would make every book's plan inert
    while start-up went on printing it.
    """
    monkeypatch.setitem(books.BOOKS, "hot", book("hot", plan="aggressive"))
    settings = Settings(risk_fraction=0.0025)

    found = booked.limits_of("hot", risk_fraction=settings.risk_fraction, max_risk_money=0.0)
    assert found is not None
    assert found.risk_fraction == plans.get("aggressive").risk_fraction == 0.005

    # 0.5% of 10,000 over a 220-a-lot stop is 0.227, rounded down to the grid.
    assert sized(settings=settings, booked=found).volume == pytest.approx(0.22)
    assert sized(settings=settings).volume == pytest.approx(0.11), (
        "the deployment's own desks must be untouched by another book's plan"
    )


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


def test_a_books_money_ceiling_reaches_the_lot_arithmetic(monkeypatch):
    """`max_risk_money` is the other input, so it has to move a volume too.

    Checked through `size` rather than on the `Limits` object, because a
    number that resolves correctly and is passed to nothing is the anti-goal.
    """
    monkeypatch.setitem(books.BOOKS, "capped", book("capped", limits=(("max_risk_money", 11.0),)))
    found = booked.limits_of("capped", risk_fraction=0.0025, max_risk_money=0.0)
    # 11 over a 220-a-lot stop is 0.05, against 0.11 on the 25 budget.
    assert sized(booked=found).volume == pytest.approx(0.05)


# ------------------------------------------------------------ the position cap


def test_the_position_cap_refuses_when_the_book_is_full():
    """The refusal, through `size`, naming the gate the journal groups on."""
    found = sized(
        booked=limits(max_positions=2),
        in_book=(("gbpusd", 1), ("audusd", -1)),
    )
    assert isinstance(found, Refusal)
    assert found.gate == booked.POSITIONS_GATE == "book-positions"
    assert "holds 2 of 2" in found.detail
    assert found.feed == "eurusd", "a refusal has to say which feed it declined"


def test_the_position_cap_admits_below_the_cap():
    """And the other half, or the cap above is indistinguishable from "always"."""
    found = sized(
        booked=limits(max_positions=3),
        in_book=(("gbpusd", 1), ("audusd", -1)),
    )
    assert not isinstance(found, Refusal)
    assert found.volume == pytest.approx(0.11), "and sizes exactly as an uncapped desk"


def test_the_position_cap_counts_the_books_own_positions_only():
    """A book is not capped by what another book holds.

    `in_book` is the book's own set, which is `by_book`'s whole job. Were the
    node-wide book passed here, two partitioned books would cap each other and
    the first one to fill would stop the second from trading at all.
    """
    everything = (("gbpusd", 1), ("audusd", -1), ("usdjpy", 1), ("usdcad", -1))
    assert isinstance(sized(booked=limits(max_positions=2), in_book=everything), Refusal)
    assert not isinstance(sized(booked=limits(max_positions=2), in_book=everything[:1]), Refusal)


# ----------------------------------------------------------------- the leg cap


def test_the_leg_cap_refuses_a_book_that_would_be_one_way_on_a_currency():
    """The 2026-11-10 failure, as a limit: eight positions, every one long USD.

    Counted in positions and not in money, for `exposure.leg_vector`'s stated
    reason - a money weighting would let one large position on a cheap
    instrument set the direction of a whole book. The module docstring of
    `risk/booked.py` says why money at risk is not available here at all.
    """
    legs = exposure.leg_vector((("gbpusd", 1), ("audusd", 1), ("eurusd", 1)))
    assert legs.get("USD") == -3.0, "a leg cap on an unmapped feed would test nothing"

    found = sized(
        booked=limits(max_leg_positions=2),
        in_book=(("gbpusd", 1), ("audusd", 1)),
    )
    assert isinstance(found, Refusal)
    assert found.gate == booked.LEG_GATE == "book-leg"
    assert "USD" in found.detail
    assert "over 2" in found.detail


def test_the_leg_cap_admits_a_book_that_nets_out():
    """Net, not gross: two positions that offset are not a concentration.

    A short GBPUSD against a long AUDUSD leaves the dollar flat, so a long
    EURUSD takes it to one - inside a cap of two that the same three positions
    all one way would breach.
    """
    found = sized(
        booked=limits(max_leg_positions=2),
        in_book=(("gbpusd", -1), ("audusd", 1)),
    )
    assert not isinstance(found, Refusal)
    assert found.volume == pytest.approx(0.11)


def test_the_leg_cap_counts_the_trade_under_consideration():
    """The cap is on the book *after* the trade, or it admits its own breach.

    `exposure.would_be` makes the same point for the currency gate. A cap
    checked against what is already held would let the position that breaches
    it through and refuse the next one, which reads in a journal as the cap
    firing one trade late.
    """
    assert not isinstance(sized(booked=limits(max_leg_positions=2), in_book=()), Refusal)
    one_short_of_the_cap = (("gbpusd", 1),)
    assert not isinstance(
        sized(booked=limits(max_leg_positions=2), in_book=one_short_of_the_cap), Refusal
    )
    assert isinstance(
        sized(booked=limits(max_leg_positions=2), in_book=(("gbpusd", 1), ("audusd", 1))),
        Refusal,
    )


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


def test_a_strategy_id_recovers_the_leaf_and_not_only_the_rule():
    """`(rule, entry)`, because a book is a set of leaves rather than of rules.

    Two books may share `zones` while only one runs `zones/arrival`, so
    attributing by rule alone would put a position in both and make the cap
    arithmetic on the wrong set.
    """
    assert sizes.leaf_of("ZonesEdge-EURUSD_E327") == ("zones", "edge")
    assert sizes.leaf_of("ZonesArrival-EURUSD_E327") == ("zones", "arrival")
    assert sizes.leaf_of("Nonsense-X") == ("", "")
    assert sizes.rule_of("ZonesArrival-EURUSD_E327") == "zones", "and the old answer is unchanged"


def test_positions_are_attributed_to_the_book_that_runs_their_leaf(monkeypatch):
    """Node-wide positions, split per book, which is what a per-book cap needs.

    Built in `strategies/` and read in `risk/` because `LEAVES` is the
    registry that maps a class to a leaf and `risk` may not import the layer
    that owns the classes.
    """
    monkeypatch.setitem(books.BOOKS, "zoned", book("zoned", leaves=(("zones", "edge"),)))
    monkeypatch.setitem(books.BOOKS, "banded", book("banded", leaves=(("bands", "edge"),)))
    monkeypatch.setenv("TRADING_BOOKS", "zoned banded")

    found = sizes.by_book(
        [
            held("EURUSD", 0.1, "ZonesEdge-EURUSD_E327"),
            held("GBPUSD", -0.1, "BandsEdge-GBPUSD_E270"),
            held("AUDUSD", 0.1, "ZonesEdge-AUDUSD_E327"),
            # A leaf no named book runs, and a class no leaf names.
            held("USDJPY", 0.1, "ZonesArrival-USDJPY_E327"),
            held("USDCAD", 0.1, "Nonsense-X"),
            # Flat, so it crowds nothing.
            held("NZDUSD", 0.0, "ZonesEdge-NZDUSD_E327"),
        ]
    )
    assert found == {
        "zoned": (("eurusd", 1), ("audusd", 1)),
        "banded": (("gbpusd", -1),),
    }


def test_no_book_named_means_no_attribution_at_all():
    """An unbooked deployment has no per-book cap to measure against.

    Empty rather than everything under `default`, for `running`'s reason: a
    node-wide limit silently becoming a per-book one on every desk at once is
    a behaviour change nobody asked for.
    """
    assert sizes.by_book([held("EURUSD", 0.1, "ZonesEdge-EURUSD_E327")]) == {}
    assert books.book_of_leaf("zones", "edge") == ""


def test_two_books_claiming_one_leaf_refuse_at_start_up(monkeypatch):
    """ "A book that cannot be attributed" is a failure even if all else works.

    Raised where a deployment is configured and not where the leaf is met: the
    second would raise inside `Actor.on_bar`, which is the 2026-11-05 shape -
    an exception per bar, every handler alive, and not one proposal sized.
    """
    monkeypatch.setitem(books.BOOKS, "first", book("first", leaves=(("zones", "edge"),)))
    monkeypatch.setitem(
        books.BOOKS, "second", book("second", leaves=(("zones", "edge"), ("bands", "edge")))
    )
    monkeypatch.setenv("TRADING_BOOKS", "first second")
    with pytest.raises(ValueError, match="cannot be attributed"):
        books.named()


def test_books_may_still_share_a_rule(monkeypatch):
    """The condition is the leaf, not the rule, and the difference is the point.

    `zones/edge` in one book and `zones/arrival` in another is attributable,
    because a `strategy_id` names the class and the class names the pair.
    """
    monkeypatch.setitem(books.BOOKS, "edges", book("edges", leaves=(("zones", "edge"),)))
    monkeypatch.setitem(books.BOOKS, "arrivals", book("arrivals", leaves=(("zones", "arrival"),)))
    monkeypatch.setenv("TRADING_BOOKS", "edges arrivals")
    assert books.named() == ("edges", "arrivals")
    assert books.book_of_leaf("zones", "edge") == "edges"
    assert books.book_of_leaf("zones", "arrival") == "arrivals"
