"""A rule sizes inside its allocation, not against the whole account.

Two layers. `node/promotion.Allocation` says how much of the portfolio a rule
may use; `strategies/_sizing` says how many units that buys given this trade's
stop. The tests that matter here are the ones about the seam between them and
about units, because both failures are silent: sizing against the account
instead of the allocation authorises every rule to risk the desk, and getting
MT5's lots confused with Nautilus's units is a position off by five orders of
magnitude.
"""

from __future__ import annotations

import pytest
from nautilus_trader.test_kit.providers import TestInstrumentProvider

from till_infinity.risk.sizing import Sizable, Stopped, lots
from till_infinity.strategies._sizing import Venue, allocated, size
from till_infinity.venues.mt5.symbols import SymbolSpec

EQUITY = 100_000.0
FRACTION = 0.0025  # the desk's default quarter of a percent


@pytest.fixture
def fx():
    return Venue.of(TestInstrumentProvider.default_fx_ccy("EUR/USD"))


# ------------------------------------------------------- the structural seam


def test_the_old_spec_still_satisfies_the_new_protocols():
    """**The claim that made this a split and not a rewrite.** `SymbolSpec` was
    not touched; naming five members instead of importing fifteen removed a
    dependency that was in the type and never in the data."""
    spec = SymbolSpec(symbol="EURUSD")
    assert isinstance(spec, Sizable)
    assert isinstance(spec, Stopped)


def test_a_nautilus_instrument_satisfies_the_sizing_contract(fx):
    """And the point of it: `risk` sizes a Nautilus instrument without
    importing Nautilus, and without MT5's field list in between."""
    assert isinstance(fx, Sizable)


def test_sizing_refuses_an_instrument_that_states_nothing():
    class Opaque:
        pass

    with pytest.raises(ValueError, match="does not state the fields"):
        Venue.of(Opaque())


# ------------------------------------------------------------ the allocation


def test_the_allocation_is_what_a_rule_sizes_against(fx):
    """**The defect this module exists to prevent.** A desk of seventeen rules
    each sizing against the full account authorises seventeen times the risk
    any one of them thinks it is taking."""
    small = size(fx, equity=EQUITY, share=0.05, risk_fraction=FRACTION, stop_distance=0.0020)
    full = size(fx, equity=EQUITY, share=1.0, risk_fraction=FRACTION, stop_distance=0.0020)
    assert small.volume > 0, f"the 5% rung sized nothing: {small.reason!r}"
    assert full.volume > 0, f"the full rung sized nothing: {full.reason!r}"
    assert full.volume == pytest.approx(small.volume * 20, rel=1e-6), (
        "the full rung should size twenty times the 5% rung, because 1.0 / 0.05 is 20"
    )
    assert small.risk_money == pytest.approx(EQUITY * 0.05 * FRACTION, rel=1e-3)


def test_a_rung_that_may_not_trade_gets_no_size(fx):
    """`Allocation.of` returns 0.0 for a rung off the ladder, and an empty
    `max_notional_per_order` mapping, which the risk engine reads as no
    permission. A zero share has to mean the same here and not "unset"."""
    out = size(fx, equity=EQUITY, share=0.0, risk_fraction=FRACTION, stop_distance=0.0020)
    assert out.volume == 0
    assert out.reason, "a zero allocation must say why there is no size"


def test_allocated_is_the_one_multiplication_the_layers_meet_at():
    assert allocated(100_000, 0.05) == pytest.approx(5_000)
    assert allocated(100_000, 0.0) == 0.0
    assert allocated(0.0, 1.0) == 0.0
    # Neither a negative balance nor a negative share is a short position.
    assert allocated(-500, 1.0) == 0.0
    assert allocated(100_000, -0.5) == 0.0


# ------------------------------------------------------------------- units


def test_the_risk_budget_is_actually_what_a_stop_costs(fx):
    """Sized, then the loss recomputed from first principles. If the units are
    wrong this is where it shows, because the two arithmetics share nothing but
    the instrument."""
    out = size(fx, equity=EQUITY, share=1.0, risk_fraction=FRACTION, stop_distance=0.0020)
    budget = EQUITY * FRACTION
    # EURUSD at a 1 multiplier: one unit moving 0.0020 costs 0.0020.
    loss = out.volume * 0.0020
    assert loss == pytest.approx(budget, rel=0.01), (
        f"{out.volume:,.0f} units stopped at 20 pips loses {loss:.2f} against a {budget:.2f} budget"
    )


def test_a_wider_stop_buys_fewer_units_in_exact_proportion(fx):
    """The relationship that makes it an R at all: double the stop, half the
    size, same money at risk."""
    tight = size(fx, equity=EQUITY, share=1.0, risk_fraction=FRACTION, stop_distance=0.0010)
    wide = size(fx, equity=EQUITY, share=1.0, risk_fraction=FRACTION, stop_distance=0.0020)
    assert tight.volume == pytest.approx(wide.volume * 2, rel=1e-6)
    assert tight.risk_money == pytest.approx(wide.risk_money, rel=1e-6)


def test_it_works_at_a_scale_where_price_is_not_about_one():
    """**`a-synthetic-at-price-one-hides-scale-bugs`, applied.** FX at 1.08 with
    a 0.00001 tick is the case every unit bug survives: a stop, a tick and a
    price are all within an order of magnitude of each other, so confusing
    them changes little. Gold is three orders of magnitude up in price, and a
    12.0 stop is 600,000 ticks rather than 20, so a tick-for-price confusion
    is a factor of 1.2 million here and invisible above.

    **The equity is the instrument's, not the suite's.** Gold's minimum size is
    1,000 units, which stopped 12.0 away costs 12,000 - so the $250 budget a
    100k account gives at a quarter of a percent cannot reach it, and an
    earlier version of this test skipped for that reason. A skipped scale test
    is the one kind this file cannot afford, so the account is sized to the
    instrument instead.
    """
    venue = Venue.of(TestInstrumentProvider.default_fx_ccy("XAU/USD"))
    stop = 12.0
    multiplier = venue.tick_value / venue.tick_size
    # Enough that the minimum size is affordable several times over, so the
    # answer is the arithmetic's and not the minimum-lot floor's.
    equity = (venue.volume_min * stop * multiplier / FRACTION) * 4
    out = size(venue, equity=equity, share=1.0, risk_fraction=FRACTION, stop_distance=stop)

    assert not out.reason, f"gold should size at this equity: {out.reason}"
    assert out.volume > venue.volume_min, (
        "the test is measuring the minimum-size floor, not the arithmetic"
    )
    loss = out.volume * stop * multiplier
    assert loss == pytest.approx(equity * FRACTION, rel=0.02), (
        f"at gold's scale {out.volume:g} units stopped {stop} away loses {loss:,.2f}, "
        f"not the {equity * FRACTION:,.2f} budget"
    )


def test_the_same_budget_buys_proportionally_less_at_a_larger_scale():
    """The cross-check on units that neither instrument gives alone: with the
    same money at risk and the same multiplier, size goes as one over the stop
    distance whatever the price level.

    **The first version of this measured `volume_max` instead.** At 50M equity
    the FX leg wanted 62.5M units against a 10M ceiling, so the ratio came out
    960 rather than 6,000 - a real clamp, correctly applied, and nothing to do
    with the proportionality being tested. The window is narrow and worth
    stating: the gold leg needs a budget over 12,000 to clear its 1,000-unit
    minimum, and the FX leg needs one under 20,000 to stay off its ceiling. So
    both ends are asserted rather than assumed, because a ratio test that
    quietly measures a limit passes for the wrong reason the moment a default
    moves.
    """
    fx_v = Venue.of(TestInstrumentProvider.default_fx_ccy("EUR/USD"))
    gold = Venue.of(TestInstrumentProvider.default_fx_ccy("XAU/USD"))
    fx_stop, gold_stop = 0.0020, 12.0
    equity = 6_000_000.0
    a = size(fx_v, equity=equity, share=1.0, risk_fraction=FRACTION, stop_distance=fx_stop)
    b = size(gold, equity=equity, share=1.0, risk_fraction=FRACTION, stop_distance=gold_stop)

    assert not a.reason, f"the fx leg refused: {a.reason!r}"
    assert not b.reason, f"the gold leg refused: {b.reason!r}"
    assert a.volume < fx_v.volume_max, (
        f"the fx leg is clamped at {fx_v.volume_max:g}; this would measure the "
        "ceiling and not the proportionality"
    )
    assert b.volume > gold.volume_min, (
        f"the gold leg is at its {gold.volume_min:g} minimum; this would measure "
        "the floor and not the proportionality"
    )
    ratio = a.volume / b.volume
    assert ratio == pytest.approx(gold_stop / fx_stop, rel=0.01), (
        f"size ratio {ratio:,.0f} should be the inverse stop ratio {gold_stop / fx_stop:,.0f}"
    )


def test_the_maximum_size_is_honoured(fx):
    """Found by the test above failing. A budget large enough to want more than
    the venue allows gets the ceiling, not the number the arithmetic asked
    for - the same direction as rounding down, and for the same reason."""
    out = size(fx, equity=10_000_000_000.0, share=1.0, risk_fraction=FRACTION, stop_distance=0.0020)
    assert out.volume == pytest.approx(fx.volume_max), (
        f"wanted the {fx.volume_max:g} ceiling, sized {out.volume:g}"
    )


def test_rounding_is_downwards_so_a_limit_is_never_breached(fx):
    """One step smaller is a rounding error; one step larger is a breached
    limit. Checked against the budget rather than against the grid, because
    the grid is where the error would be invisible."""
    out = size(fx, equity=EQUITY, share=1.0, risk_fraction=FRACTION, stop_distance=0.00017)
    assert out.risk_money <= EQUITY * FRACTION * 1.0000001, (
        f"risked {out.risk_money:.4f} against a {EQUITY * FRACTION:.4f} budget"
    )


# ------------------------------------------------------------- the refusals


def test_a_stop_at_the_entry_is_refused_not_sized_enormously(fx):
    out = size(fx, equity=EQUITY, share=1.0, risk_fraction=FRACTION, stop_distance=0.0)
    assert out.volume == 0
    assert "stop" in out.reason


def test_a_budget_below_the_minimum_size_refuses_by_default(fx):
    """And says what it would have cost. `floor_to_min` defaults to 0, so the
    minimum-lot path stays off until a ceiling is set - the alternative, taking
    the minimum whenever the budget falls short, has no bound at all."""
    out = size(fx, equity=200.0, share=0.05, risk_fraction=FRACTION, stop_distance=0.0050)
    assert out.volume == 0
    assert "minimum" in out.reason, out.reason
    assert "ceiling" in out.reason, out.reason


def test_the_minimum_lot_ceiling_is_opt_in_and_bounded(fx):
    """With a ceiling set, the minimum size is taken and the overshoot is
    reported - the number that says how far over budget the trade is."""
    args = {"equity": 200.0, "share": 0.05, "risk_fraction": FRACTION, "stop_distance": 0.0050}
    off = size(fx, **args)
    on = size(fx, **args, floor_to_min=10.0)
    assert off.volume == 0
    assert on.volume > 0, "a ceiling above the cost should allow the minimum size"
    assert on.overshoot > 1.0, "taking the minimum over budget must report an overshoot"


def test_the_two_layers_compose_with_the_real_allocation_object():
    """Against `promotion.Allocation` itself rather than a hand-written share,
    so a change to the rungs' shares fails here."""
    from till_infinity.node.evaluate.promotion import Allocation, Rung

    alloc = Allocation()
    venue = Venue.of(TestInstrumentProvider.default_fx_ccy("EUR/USD"))
    sizes = {
        rung: size(
            venue,
            equity=EQUITY,
            share=alloc.of(rung),
            risk_fraction=FRACTION,
            stop_distance=0.0020,
        )
        for rung in (Rung.SMALL, Rung.FULL, Rung.DISCOVERED)
    }
    assert sizes[Rung.DISCOVERED].volume == 0, "a rung off the ladder may not trade"
    assert 0 < sizes[Rung.SMALL].volume < sizes[Rung.FULL].volume
    assert sizes[Rung.SMALL].risk_money == pytest.approx(
        sizes[Rung.FULL].risk_money * alloc.small / alloc.full, rel=1e-6
    )


def test_the_arithmetic_is_the_same_one_risk_already_measured(fx):
    """Not a reimplementation. Sizing against an explicit allocation must equal
    calling `lots` with that allocation as its equity, or this module has grown
    arithmetic of its own that nothing has measured."""
    direct = lots(fx, equity=EQUITY * 0.05, risk_fraction=FRACTION, stop_distance=0.0020)
    through = size(fx, equity=EQUITY, share=0.05, risk_fraction=FRACTION, stop_distance=0.0020)
    assert through.volume == direct.volume
    assert through.risk_money == pytest.approx(direct.risk_money)


def test_zones_sizes_from_its_stop_by_default_not_one_flat_unit():
    """On the live node `zones` traded `trade_size` = 1 unit of everything: $1 of EURUSD,
    which Deriv refused as under its $1 minimum stake, and $44,000 of R_75. With the 0.5%
    default it risks the same money on every symbol: $10,000 x 0.5% = $50 over a 20-pip
    stop on EURUSD. Set to 0 (the control) it is back to the flat unit."""
    from decimal import Decimal
    from types import SimpleNamespace

    from nautilus_trader.model.data import BarType
    from nautilus_trader.model.identifiers import InstrumentId, Venue

    from till_infinity.strategies._sizing import quantity_for
    from till_infinity.strategies.zones import ZonesConfig
    from till_infinity.venues.deriv.parsing.instruments import parse_deriv_symbol

    eurusd = parse_deriv_symbol(
        {"underlying_symbol": "frxEURUSD", "market": "forex", "pip_size": 0.00001}, Venue("DERIV")
    )

    def sized(**overrides):
        config = ZonesConfig(
            instrument_id=InstrumentId.from_str("frxEURUSD.DERIV"),
            bar_type=BarType.from_str("frxEURUSD.DERIV-5-MINUTE-LAST-EXTERNAL"),
            trade_size=Decimal("1"),
            **overrides,
        )
        strategy = SimpleNamespace(
            config=config,
            instrument=eurusd,
            portfolio=SimpleNamespace(equity=lambda venue: 10_000.0),
            log=SimpleNamespace(info=lambda message: None),
        )
        return float(quantity_for(strategy, 0.0020))

    assert sized() * 0.0020 == pytest.approx(50.0, rel=1e-3)
    assert sized(risk=0.0) == 1.0


RISK_RULES = ("acceleration", "bb_reversion", "breakout", "conformal_reversion", "crt",
              "identity", "knn_vote", "macd_pullback", "origins", "retest", "rsi", "sma_cross",
              "structure_break")  # fmt: skip


@pytest.mark.parametrize("rule", RISK_RULES)
def test_each_rule_built_by_the_node_risks_half_a_percent_not_one_flat_unit(rule, monkeypatch):
    """These rules shipped with `risk = 0`: the node's flat one unit of anything, $1 of
    EURUSD that Deriv refuses and $44,000 of R_75. Built the way production builds them,
    each now risks 0.5% of a $10,000 account, $50, on a 20-pip EURUSD stop."""
    from types import SimpleNamespace

    from nautilus_trader.model.identifiers import Venue

    from till_infinity.node import desks
    from till_infinity.strategies._sizing import quantity_for
    from till_infinity.venues.deriv.parsing.instruments import parse_deriv_symbol

    monkeypatch.setenv("TRADING_STRATEGIES", rule)
    monkeypatch.setenv("TRADING_SYMBOLS", "frxEURUSD")
    built, _ = desks.build("DERIV")
    if not built:
        pytest.skip(f"{rule} builds no desk on Deriv (see desks.unfed)")
    eurusd = parse_deriv_symbol(
        {"underlying_symbol": "frxEURUSD", "market": "forex", "pip_size": 0.00001}, Venue("DERIV")
    )
    strategy = SimpleNamespace(
        config=built[0].config,
        instrument=eurusd,
        portfolio=SimpleNamespace(equity=lambda venue: 10_000.0),
        log=SimpleNamespace(info=lambda message: None),
    )
    assert float(quantity_for(strategy, 0.0020)) * 0.0020 == pytest.approx(50.0, rel=1e-3)
