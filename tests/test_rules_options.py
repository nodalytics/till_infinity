"""The options rules in `strategies/options/`: leg arithmetic, and the
production class driven on a simulated Bybit chain with venue greeks.

A hedger that trades inside its band, hedges the wrong way or keeps hedging on
a frozen greeks feed raises nothing - it fills. So each property is asserted
through the rule, with a control that shows the same path does fire.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from nautilus_trader.model.enums import OptionKind, OrderSide
from nautilus_trader.model.identifiers import InstrumentId

from till_infinity.strategies.options._legs import (
    Contract,
    Greeks,
    Leg,
    book_delta,
    by_percentile,
    hedge_size,
    index_fee,
    nearest_expiry,
    stale,
    stress_loss,
)
from till_infinity.strategies.options.delta_neutral import DeltaNeutral, DeltaNeutralConfig

NS = 1_000_000_000
T0 = 1_700_000_000 * NS
SPOT = 37_000.0
STRIKES = range(30_000, 45_000, 1_000)
EXPIRY = T0 + 30 * 86_400 * NS
PERP = InstrumentId.from_str("BTCUSDT-LINEAR.BYBIT")
CALL = InstrumentId.from_str("BTC-30NOV23-42000-C-USDT-OPTION.BYBIT")
PUT = InstrumentId.from_str("BTC-30NOV23-33000-P-USDT-OPTION.BYBIT")


def _contract(kind, strike, expiry=EXPIRY, underlying="BTC"):
    return Contract(f"{kind.name}{strike}", kind, float(strike), expiry, underlying)


# ------------------------------------------------------------------ arithmetic


def test_strike_selection_takes_the_tutorials_percentiles_on_the_nearest_expiry():
    """0.20 delta targets pick the 80th-percentile call and the 20th-percentile
    put of the soonest live expiry; an expired and a later expiry are the
    controls, and a different underlying must not be mixed in."""
    chain = [_contract(k, s) for s in STRIKES for k in (OptionKind.CALL, OptionKind.PUT)]
    chain += [_contract(OptionKind.CALL, 99_000, expiry=T0 - 1)]
    chain += [_contract(OptionKind.CALL, 98_000, expiry=EXPIRY + NS)]
    chain += [_contract(OptionKind.CALL, 97_000, underlying="ETH")]
    near = nearest_expiry(chain, "BTC", T0)
    assert {c.expiry_ns for c in near} == {EXPIRY}
    assert by_percentile(near, OptionKind.CALL, 0.8).strike == 42_000
    assert by_percentile(near, OptionKind.PUT, 0.2).strike == 33_000


def test_book_delta_sums_legs_and_hedge_and_refuses_a_leg_with_no_reading():
    """A short 0.2-delta call and short -0.2 put net to zero; a held leg with
    no reading makes the delta unknown rather than silently zero."""
    call, put = _contract(OptionKind.CALL, 42_000), _contract(OptionKind.PUT, 33_000)
    legs = [Leg(call, -1.0), Leg(put, -1.0)]
    greeks = {call.id: Greeks(0.2, 0, 0, 0, T0), put.id: Greeks(-0.2, 0, 0, 0, T0)}
    assert book_delta(legs, greeks, 0.0) == pytest.approx(0.0)
    assert book_delta(legs, greeks, 0.3) == pytest.approx(0.3)
    assert book_delta(legs, {call.id: greeks[call.id]}, 0.0) is None


def test_hedge_size_is_zero_inside_the_band_and_returns_delta_to_zero_outside():
    assert hedge_size(0.49, 0.5, 0.001) == 0.0
    assert hedge_size(-0.5, 0.5, 0.001) == 0.0
    assert hedge_size(0.734, 0.5, 0.001) == pytest.approx(-0.734)
    assert hedge_size(-0.7345, 0.5, 0.001) == pytest.approx(0.734)


def test_stale_names_missing_and_old_readings_and_passes_fresh_ones():
    call, put = _contract(OptionKind.CALL, 42_000), _contract(OptionKind.PUT, 33_000)
    legs = [Leg(call, -1.0), Leg(put, -1.0)]
    now = T0 + 100 * NS
    fresh = {call.id: Greeks(0.2, 0, 0, 0, now - 5 * NS), put.id: Greeks(-0.2, 0, 0, 0, now)}
    assert stale(legs, fresh, now, 10) == []
    old = {**fresh, put.id: Greeks(-0.2, 0, 0, 0, now - 11 * NS)}
    assert stale(legs, old, now, 10) == [put.id]
    assert stale(legs, {put.id: fresh[put.id]}, now, 10) == [call.id]


def test_stress_loss_is_the_worse_gap_through_a_short_strike():
    """30% up takes spot to 48,100, 6,100 through the 42,000 call; 30% down
    to 25,900, 7,100 through the 33,000 put. A gap that stays between the
    strikes is the control and costs nothing at expiry."""
    unit = [
        Leg(_contract(OptionKind.CALL, 42_000), -1.0),
        Leg(_contract(OptionKind.PUT, 33_000), -1.0),
    ]
    assert stress_loss(unit, SPOT, 0.30) == pytest.approx(7_100.0)
    assert stress_loss(unit, SPOT, 0.05) == 0.0
    assert stress_loss([Leg(unit[0].contract, -2.0)], SPOT, 0.30) == pytest.approx(12_200.0)


def test_option_fee_is_on_the_index_and_capped_at_seven_percent_of_the_price():
    """Bybit's own worked examples: 0.3 BTC at index 42,000 is 2.52 USDT at a
    3,000 price, and the 7% cap binds at a 30 price for 0.63."""
    assert index_fee(0.0002, 42_000, 3_000, 0.3, 0.07) == pytest.approx(2.52)
    assert index_fee(0.0002, 42_000, 30, 0.3, 0.07) == pytest.approx(0.63)


# ------------------------------------------------------------------ the engine


def _instruments():
    from nautilus_trader.model.currencies import BTC, USDT
    from nautilus_trader.model.identifiers import Symbol
    from nautilus_trader.model.instruments import CryptoOption, CryptoPerpetual
    from nautilus_trader.model.objects import Price, Quantity

    common = {
        "margin_init": Decimal("0.1"),
        "margin_maint": Decimal("0.05"),
        "maker_fee": Decimal("0.0002"),
    }
    perp = CryptoPerpetual(
        PERP, Symbol("BTCUSDT"), BTC, USDT, USDT, False, 1, 3,
        Price.from_str("0.1"), Quantity.from_str("0.001"), T0, T0,
        min_quantity=Quantity.from_str("0.001"), taker_fee=Decimal("0.00055"), **common,
    )  # fmt: skip
    options = []
    for strike in STRIKES:
        for kind, letter in ((OptionKind.CALL, "C"), (OptionKind.PUT, "P")):
            symbol = f"BTC-30NOV23-{strike}-{letter}-USDT-OPTION"
            iid = InstrumentId.from_str(f"{symbol}.BYBIT")
            option = CryptoOption(
                iid,
                Symbol(symbol),
                BTC,
                USDT,
                USDT,
                False,
                kind,
                Price.from_int(strike),
                T0,
                EXPIRY,
                1,
                2,
                Price.from_str("0.1"),
                Quantity.from_str("0.01"),
                T0,
                T0,
                min_quantity=Quantity.from_str("0.01"),
                taker_fee=Decimal("0.0003"),
                **common,
            )
            options.append(option)
    return perp, options


def _quote(iid, bid, ask, size, places, ts):
    from nautilus_trader.model.data import QuoteTick
    from nautilus_trader.model.objects import Price, Quantity

    qty = Quantity(size, places)
    return QuoteTick(iid, Price(bid, 1), Price(ask, 1), qty, qty, ts, ts)


def _greeks(iid, delta, ts):
    from nautilus_trader.model.data import OptionGreeks

    return OptionGreeks(iid, delta, 1e-4, 30.0, -20.0, 1.0, 0.5, 0.49, 0.51, SPOT, None, ts, ts)


def _data(seconds, call_delta, put_delta=lambda s: -0.2, put_until=None, perp_until=None):
    """A quote and a greeks reading a second; `*_until` stops that feed."""
    out = []
    for s in range(seconds):
        ts = T0 + s * NS
        if perp_until is None or s < perp_until:
            out.append(_quote(PERP, SPOT, SPOT + 0.1, 50, 3, ts))
        out += [_quote(leg, 500.0, 510.0, 10, 2, ts) for leg in (CALL, PUT)]
        out.append(_greeks(CALL, call_delta(s), ts + 1))
        if put_until is None or s < put_until:
            out.append(_greeks(PUT, put_delta(s), ts + 1))
    return out


def _run(data, **overrides):
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import USDT
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.objects import Money

    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(log_level="ERROR"))
    )
    engine.add_venue(
        venue=Venue("BYBIT"),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=None,
        starting_balances=[Money(10_000_000, USDT)],
    )
    perp, options = _instruments()
    engine.add_instrument(perp)
    for option in options:
        engine.add_instrument(option)
    engine.add_data(data)
    config = {
        "instrument_id": PERP,
        "option_family": "BTC",
        "enter_strangle": True,
        "rehedge_interval_seconds": 5,
        "greeks_stale_seconds": 5,
        "feed_stale_seconds": 5,
        **overrides,
    }
    strategy = DeltaNeutral(DeltaNeutralConfig(**config))
    engine.add_strategy(strategy)
    engine.run()
    hedges = list(engine.cache.orders(instrument_id=PERP))
    sold = {i: float(strategy.portfolio.net_position(i)) for i in (CALL, PUT)}
    delta = book_delta(
        strategy.legs(), strategy.readings, float(strategy.portfolio.net_position(PERP))
    )
    engine.dispose()
    return strategy, hedges, sold, delta


def _rising(s):
    """A driven rally: the short call's delta climbs from 0.2 to 0.9 after second 10."""
    return 0.2 if s < 10 else min(0.9, 0.2 + 0.05 * (s - 10))


def test_a_driven_move_is_hedged_back_inside_the_band():
    """The call's delta climbs to 0.9 while the put's falls to -0.02, so the
    unhedged book reaches -0.88 coins. Every hedge must buy the perpetual, and
    the book must end inside the 0.5 band - a sign error sells and doubles it."""
    strategy, hedges, sold, delta = _run(
        _data(40, _rising, put_delta=lambda s: min(-0.02, -0.2 + 0.01 * s)),
        rehedge_delta_band=0.5,
    )
    assert sold == {CALL: -1.0, PUT: -1.0}
    assert hedges, "the move crossed the band and nothing was hedged"
    assert all(o.side == OrderSide.BUY for o in hedges)
    assert abs(delta) <= 0.5
    assert strategy.counts["hedged"] == len(hedges)


def test_no_hedge_inside_the_band():
    """The control for the one above: the call's delta drifts to 0.4 and the
    book to -0.25, inside the band. The check ran - `inside_band` counts it -
    and traded nothing."""
    strategy, hedges, sold, delta = _run(
        _data(40, lambda s: 0.2 + 0.005 * s, put_delta=lambda s: -0.2 + 0.00125 * s),
        rehedge_delta_band=0.5,
    )
    assert sold == {CALL: -1.0, PUT: -1.0}
    assert hedges == []
    assert strategy.counts["inside_band"] > 0
    assert abs(delta) <= 0.5


def test_the_position_cap_refuses_a_strangle_that_would_pass_it():
    """One contract a leg against a 0.5 cap: nothing is sold, and the refusal
    is counted rather than silent. The control is the same run at a cap of 1,
    where both legs fill."""
    strategy, _, sold, _ = _run(_data(5, lambda s: 0.2), max_contracts=Decimal("0.5"))
    assert sold == {CALL: 0.0, PUT: 0.0}
    assert strategy.counts["capped"] == 1
    control, _, filled, _ = _run(_data(5, lambda s: 0.2), max_contracts=Decimal("1"))
    assert filled == {CALL: -1.0, PUT: -1.0}
    assert control.counts["capped"] == 0


def test_a_greeks_outage_on_one_leg_pauses_hedging():
    """The put's greeks stop at second 3 and the call's delta then rallies out
    of the band. The book's delta is no longer known, so no hedge goes out and
    each pause is counted. `test_a_driven_move_is_hedged_back_inside_the_band`
    is the control: the same rally with both feeds live hedges."""
    strategy, hedges, sold, _ = _run(_data(40, _rising, put_until=3))
    assert sold == {CALL: -1.0, PUT: -1.0}
    assert hedges == []
    assert strategy.counts["paused_greeks"] > 0


def test_a_hedge_feed_outage_pauses_hedging_and_a_live_feed_does_not():
    """Perpetual quotes stop at second 3: hedging into a book last seen
    minutes ago is a fill at a price nobody quoted. Control: the same rally
    with the feed live hedges."""
    strategy, hedges, _, _ = _run(_data(40, _rising, perp_until=3))
    assert hedges == []
    assert strategy.counts["paused_feed"] > 0
    control, live, _, _ = _run(_data(40, _rising))
    assert live
    assert control.counts["paused_feed"] == 0
