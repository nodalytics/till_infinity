"""The conformal band touch on Deriv: warmed from history, reported to the basket hold,
and bought as a rise/fall contract by `options/conformal_binary`."""

from __future__ import annotations

import json
import math
from decimal import Decimal

import numpy as np
import pytest
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import AccountType, OmsType, OrderSide
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.objects import Money, Price, Quantity

from till_infinity.indicators.conformal import OnlineConformal
from till_infinity.risk.overlap import COOLDOWN_KEY, cool
from till_infinity.strategies._conformal import replay, touch
from till_infinity.strategies.conformal_reversion import (
    ConformalReversion,
    ConformalReversionConfig,
)
from till_infinity.strategies.options.conformal_binary import (
    ConformalBinary,
    ConformalBinaryConfig,
)
from till_infinity.venues.deriv.contracts import ContractSpec, contract_instrument
from till_infinity.venues.deriv.parsing.instruments import parse_deriv_symbol

VENUE = Venue("DERIV")
NS = 1_000_000_000
T0 = 1_700_000_040 * NS
R75 = parse_deriv_symbol(
    {"underlying_symbol": "R_75", "market": "synthetic_index", "pip_size": 0.0001}, VENUE
)
BAR_TYPE = BarType.from_str("R_75.DERIV-1-MINUTE-LAST-EXTERNAL")
CALL = contract_instrument(ContractSpec.parse("R_75:CALL:5m"), VENUE, USD, T0)
PUT = contract_instrument(ContractSpec.parse("R_75:PUT:5m"), VENUE, USD, T0)


def _closes(n=400, seed=3, tail=()):
    rng = np.random.default_rng(seed)
    return list(20_000.0 * np.exp(np.cumsum(rng.normal(0, 0.001, n)))) + list(tail)


def _bars(closes):
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        ts = T0 + (i + 1) * 60 * NS
        hi, lo = max(prev, c) * 1.0002, min(prev, c) * 0.9998
        out.append(Bar(BAR_TYPE, Price(prev, 4), Price(hi, 4), Price(lo, 4), Price(c, 4),
                       Quantity(1, R75.size_precision), ts, ts))  # fmt: skip
        prev = c
    return out


def _engine(instruments):
    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(log_level="ERROR"))
    )
    engine.add_venue(
        venue=VENUE, oms_type=OmsType.HEDGING, account_type=AccountType.MARGIN,
        base_currency=USD, starting_balances=[Money(100_000, USD)],
    )  # fmt: skip
    for instrument in instruments:
        engine.add_instrument(instrument)
    return engine


def test_a_band_warmed_from_history_is_the_band_the_live_bars_build():
    """After a restart the band is rebuilt by `replay` from requested history. It must
    equal what `on_bar` built from the same closes, or the first live touches after
    every deploy trade a different band. A wrong centre period is the control."""
    closes = [round(c, 4) for c in _closes()]
    engine = _engine([R75])
    engine.add_data(_bars(closes))
    rule = ConformalReversion(
        ConformalReversionConfig(
            instrument_id=R75.id, bar_type=BAR_TYPE, trade_size=Decimal(1), warm_bars=0
        )
    )
    engine.add_strategy(rule)
    engine.run()
    live = rule.calibrator.band
    engine.dispose()

    warmed = OnlineConformal(target=0.1, window=250, gamma=0.02)
    replay(warmed, closes, 20)
    other = OnlineConformal(target=0.1, window=250, gamma=0.02)
    replay(other, closes, 10)
    assert not math.isnan(live)
    assert warmed.band == pytest.approx(live, rel=1e-9)
    assert other.band != live


def test_the_rule_reports_its_touch_so_a_basket_hold_can_reset():
    """A basket close holds the bet off until the rule's signal turns. A rule that never
    reports its signal stays locked out for the hold's full 24 hours."""
    engine = _engine([R75])
    engine.add_data(_bars(_closes()))
    rule = ConformalReversion(
        ConformalReversionConfig(
            instrument_id=R75.id, bar_type=BAR_TYPE, trade_size=Decimal(1), warm_bars=0
        )
    )
    engine.add_strategy(rule)
    cool(engine.cache, [(R75.id, 1)], 0, T0)
    engine.run()
    held = json.loads(engine.cache.get(COOLDOWN_KEY).decode())
    engine.dispose()
    (record,) = held.values()
    assert str(rule.id) in record["reset"]


def test_a_touch_is_signed_by_its_side_of_the_centre_and_nothing_inside():
    assert touch(90.0, 100.0, 5.0) == 1
    assert touch(110.0, 100.0, 5.0) == -1
    assert touch(97.0, 100.0, 5.0) == 0
    assert touch(50.0, 100.0, math.nan) == 0


def _binary(tail, instruments=(R75, CALL, PUT)):
    closes = _closes(tail=tail)
    engine = _engine(list(instruments))
    engine.add_data(_bars(closes))
    rule = ConformalBinary(
        ConformalBinaryConfig(instrument_id=R75.id, bar_type=BAR_TYPE, warm_bars=0)
    )
    engine.add_strategy(rule)
    engine.run()
    orders = [
        (o.instrument_id, o.side, o.ts_init) for o in engine.cache.orders(strategy_id=rule.id)
    ]
    engine.dispose()
    return closes, orders


def test_a_drop_through_the_band_buys_the_call_and_a_rise_the_put():
    """The last bar moves 3% against 0.1% noise, far past any band the noise built."""
    for tail, want in (((19_000.0,), CALL.id), ((21_500.0,), PUT.id)):
        closes, orders = _binary(tail)
        last = T0 + len(closes) * 60 * NS
        at_last = [o for o in orders if o[2] >= last]
        assert at_last == [(want, OrderSide.BUY, at_last[0][2])]


def test_every_buy_is_on_the_side_of_its_bar_against_the_centre():
    """Over 400 noise bars the band is touched about one bar in ten, so this asserts
    across many buys, not one."""
    closes, orders = _binary(())
    buys = [o for o in orders if o[1] == OrderSide.BUY]
    assert len(buys) >= 5
    for instrument, _, ts in buys:
        i = (ts - T0) // (60 * NS) - 1
        centre = sum(closes[i - 19 : i + 1]) / 20
        assert (closes[i] < centre) == (instrument == CALL.id)


def test_a_touch_held_for_two_bars_is_one_contract():
    """An entry is the touch starting. Two bars past the band are one bet; buying on
    both would double it."""
    closes, orders = _binary((19_000.0, 18_500.0))
    first = T0 + (len(closes) - 1) * 60 * NS
    assert len([o for o in orders if o[2] >= first and o[1] == OrderSide.BUY]) == 1


def test_without_its_contracts_listed_the_rule_buys_nothing():
    _, orders = _binary((19_000.0,), instruments=(R75,))
    assert orders == []
