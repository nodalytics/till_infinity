"""Deriv fixed-payout contracts: the closed-form fair value, and the rule that
buys only below it.

The fair value is the instrument here - a quote minus it is the house margin -
so it is checked against a Monte Carlo of the same process, and a wrong
volatility is the control that shows the check can fail.
"""

from __future__ import annotations

import math
from decimal import Decimal

import numpy as np
import pytest
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.data import QuoteTick, TradeTick
from nautilus_trader.model.enums import AccountType, AggressorSide, OmsType
from nautilus_trader.model.identifiers import InstrumentId, TradeId, Venue
from nautilus_trader.model.objects import Money, Price, Quantity

from till_infinity.strategies.options._deriv_fair import YEAR_S, absolute, fair
from till_infinity.strategies.options.deriv_binary import DerivBinary, DerivBinaryConfig
from till_infinity.venues.deriv.contracts import ContractSpec, contract_instrument
from till_infinity.venues.deriv.parsing.instruments import parse_deriv_symbol

SPOT = 1_000.0
SIGMA = 0.75
SECONDS = 300.0
TICK = 2.0
UP, DOWN = SPOT * 1.004, SPOT * 0.996
PATHS = 200_000


def _paths(sigma=SIGMA, seed=11):
    """Driftless GBM watched every `TICK` seconds, as a Volatility index ticks."""
    rng = np.random.default_rng(seed)
    steps = int(SECONDS / TICK)
    dt = TICK / YEAR_S
    z = rng.standard_normal((PATHS, steps))
    return SPOT * np.exp(np.cumsum(-0.5 * sigma * sigma * dt + sigma * math.sqrt(dt) * z, axis=1))


CASES = {
    "CALL": (None, None, lambda p: p[:, -1] > SPOT),
    "PUT": (None, None, lambda p: p[:, -1] < SPOT),
    "HIGHER": (UP, None, lambda p: p[:, -1] > UP),
    "LOWER": (DOWN, None, lambda p: p[:, -1] < DOWN),
    "ONETOUCH": (UP, None, lambda p: p.max(axis=1) >= UP),
    "NOTOUCH": (DOWN, None, lambda p: p.min(axis=1) > DOWN),
    "EXPIRYRANGE": (UP, DOWN, lambda p: (p[:, -1] > DOWN) & (p[:, -1] < UP)),
    "EXPIRYMISS": (UP, DOWN, lambda p: (p[:, -1] <= DOWN) | (p[:, -1] >= UP)),
}


@pytest.fixture(scope="module")
def paths():
    return _paths()


@pytest.mark.parametrize("kind", sorted(CASES))
def test_fair_value_matches_a_monte_carlo_of_the_same_gbm(kind, paths):
    """Within 4 standard errors of 200,000 paths (se <= 0.0011). Touch barriers
    are watched once a tick, so the closed form carries the Broadie-Glasserman
    shift; without it ONETOUCH reads 0.084 against a simulated 0.075."""
    barrier, barrier2, hit = CASES[kind]
    simulated = hit(paths).mean()
    se = math.sqrt(simulated * (1 - simulated) / PATHS)
    value = fair(kind, SPOT, SIGMA, SECONDS, barrier, barrier2, tick_seconds=TICK)
    assert abs(value - simulated) < 4 * se, (value, simulated, se)


def test_a_wrong_volatility_fails_the_same_comparison(paths):
    """The control: priced at 0.85 instead of the 0.75 that generated the
    paths, a Higher contract is off by more than 4 standard errors."""
    _, _, hit = CASES["HIGHER"]
    simulated = hit(paths).mean()
    se = math.sqrt(simulated * (1 - simulated) / PATHS)
    assert abs(fair("HIGHER", SPOT, 0.85, SECONDS, UP) - simulated) > 4 * se


def test_complementary_contracts_sum_to_one_and_rise_sits_just_under_a_half():
    """A martingale's median is below its mean, so Rise is N(-sigma sqrt(T)/2),
    0.49954 here: a quote of 0.5 is already a margin."""
    rise = fair("CALL", SPOT, SIGMA, SECONDS)
    assert rise + fair("PUT", SPOT, SIGMA, SECONDS) == pytest.approx(1.0)
    assert rise == pytest.approx(0.49954, abs=1e-5)
    between = fair("EXPIRYRANGE", SPOT, SIGMA, SECONDS, UP, DOWN)
    assert between + fair("EXPIRYMISS", SPOT, SIGMA, SECONDS, UP, DOWN) == pytest.approx(1.0)
    assert fair("ONETOUCH", SPOT, SIGMA, SECONDS, UP) > fair("HIGHER", SPOT, SIGMA, SECONDS, UP)


def test_relative_barriers_are_offsets_and_unsigned_ones_are_prices():
    assert absolute(1000.0, "+20") == 1020.0
    assert absolute(1000.0, "-0.5") == 999.5
    assert absolute(1000.0, "1015") == 1015.0
    assert absolute(1000.0, None) is None


# ------------------------------------------------------------------ the engine

NS = 1_000_000_000
T0 = 1_700_000_000 * NS
VENUE = Venue("DERIV")


def _contract(underlying="R_75", kind="CALL"):
    spec = ContractSpec.parse(f"{underlying}:{kind}:5m")
    return contract_instrument(spec, VENUE, USD, T0)


def _underlying(symbol="R_75"):
    return parse_deriv_symbol(
        {"underlying_symbol": symbol, "market": "synthetic_index", "pip_size": 0.0001}, VENUE
    )


def _quote(contract, n, quote, age_s=0.0):
    """The contract quoted at `quote` per unit of payout on tick `n`, arriving `age_s` after it."""
    ts = T0 + n * NS
    px = Price(quote, 4)
    size = Quantity(10, 2)
    return QuoteTick(contract.id, px, px, size, size, ts_event=ts, ts_init=ts + int(age_s * NS))


def _tick(underlying, n, age_s=0.0):
    ts = T0 + n * NS
    return TradeTick(
        underlying.id, Price(SPOT, 4), Quantity(1, 2), AggressorSide.NO_AGGRESSOR, TradeId(f"t{n}"),
        ts_event=ts, ts_init=ts + int(age_s * NS),
    )  # fmt: skip


def _run(data, *, desk="R_75", instruments=None, balance=10_000, **overrides):
    """Backtest the rule on the desk's underlying, with `instruments` listed on the venue."""
    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(log_level="ERROR"))
    )
    engine.add_venue(
        venue=VENUE,
        oms_type=OmsType.HEDGING,
        account_type=AccountType.CASH,
        base_currency=USD,
        starting_balances=[Money(balance, USD)],
    )
    for instrument in instruments or [_underlying(), _contract()]:
        engine.add_instrument(instrument)
    engine.add_data(data)
    config = {
        "instrument_id": InstrumentId.from_str(f"{desk}.DERIV"),
        "buy_contracts": True,
        **overrides,
    }
    strategy = DerivBinary(DerivBinaryConfig(**config))
    engine.add_strategy(strategy)
    engine.run()
    orders = list(engine.cache.orders(strategy_id=strategy.id))
    engine.dispose()
    return strategy, orders


FAIR_RISE = 0.49954
R75, CALL = _underlying(), _contract()


def _priced_at(n, quote, **kw):
    return [_tick(R75, n, **kw), _quote(CALL, n, quote, **kw)]


def test_buys_only_a_quote_below_fair_by_the_margin_and_logs_every_quote():
    """Three quotes: 3 points over fair (what Deriv quoted R_75 at, 2026-12-13),
    1 point under (inside a 2-point margin) and 3 under. Only the last buys;
    all three are priced and kept, which is the data the margin study needs."""
    quotes = [FAIR_RISE + 0.03, FAIR_RISE - 0.01, FAIR_RISE - 0.03]
    data = [d for n, q in enumerate(quotes) for d in _priced_at(n, q)]
    strategy, orders = _run(data, max_open=5)
    assert strategy.counts["priced"] == 3
    assert [round(gap, 3) for *_, gap in strategy.seen] == [0.03, -0.01, -0.03]
    assert len(orders) == 1
    assert strategy.counts["bought"] == 1


def test_a_buy_is_a_stake_on_the_contract_capped_at_fair_less_the_margin():
    """The order is on the contract, not the index, and its quantity is the
    stake in dollars - filled as 7.5 units of payout at 0.40 each."""
    strategy, orders = _run(_priced_at(0, 0.40), trade_size=Decimal("3"))
    (order,) = orders
    assert order.instrument_id == CALL.id
    assert order.init_event.quote_quantity
    assert float(order.init_event.quantity) == 3.0
    assert float(order.quantity) == pytest.approx(3.0 / 0.40)
    assert strategy.counts["bought"] == 1


def test_a_quote_is_priced_only_at_the_spot_it_was_quoted_on():
    """A quote with no tick at its own time is not priced at a neighbour's spot,
    which would put a tick of noise into the gap. The control has its tick."""
    strategy, orders = _run([_quote(CALL, 0, 0.40), _tick(R75, 1)])
    assert strategy.counts["no_spot"] == 1
    assert strategy.counts["priced"] == 0
    assert orders == []
    control, bought = _run(_priced_at(0, 0.40))
    assert control.counts["priced"] == 1
    assert len(bought) == 1


def test_an_index_with_jumps_is_refused_and_a_gbm_index_is_not():
    """Jump 75 realises 1.322x its name (quant-research `deriving.md`), so GBM
    prices it wrong; the same cheap quote on R_75 is the control and buys."""
    jd, jd_call = _underlying("JD75"), _contract("JD75")
    strategy, orders = _run(
        [_tick(jd, 0), _quote(jd_call, 0, 0.40)], desk="JD75", instruments=[jd, jd_call],
    )  # fmt: skip
    assert strategy.counts["not_gbm"] == 1
    assert orders == []
    control, bought = _run(_priced_at(0, 0.40))
    assert control.counts["priced"] == 1
    assert len(bought) == 1


def test_a_stale_quote_is_not_priced():
    """A spot 30 s old against a 10 s limit is a stalled feed, not a cheap
    quote. The control is the same quote 1 s old."""
    strategy, orders = _run(_priced_at(0, 0.40, age_s=30.0))
    assert strategy.counts["stale"] == 1
    assert orders == []
    control, bought = _run(_priced_at(0, 0.40, age_s=1.0))
    assert len(bought) == 1
    assert control.counts["stale"] == 0


def test_the_open_contract_cap_refuses_a_second_buy_while_the_first_runs():
    """Two cheap quotes a second apart on 300 s contracts: at `max_open` 1 the
    second is refused, at 2 (the control) both buy."""
    cheap = _priced_at(0, 0.40) + _priced_at(1, 0.40)
    strategy, orders = _run(cheap, max_open=1)
    assert len(orders) == 1
    assert strategy.counts["capped"] == 1
    _, both = _run(cheap, max_open=2)
    assert len(both) == 2


def test_a_refused_buy_frees_its_slot_instead_of_holding_it_to_expiry():
    """With $2 and a $3 stake each buy is refused before it is sent. The cap counts
    what the cache holds, so the next cheap quote tries again; reserving a slot per
    order until its contract's expiry would sit out five minutes with nothing open."""
    cheap = _priced_at(0, 0.40) + _priced_at(1, 0.40)
    strategy, orders = _run(cheap, max_open=1, balance=2, trade_size=Decimal("3"))
    assert len(orders) == 2
    assert all(o.is_closed and o.filled_qty == 0 for o in orders)
    assert strategy.counts["capped"] == 0


def test_a_quote_arriving_after_a_newer_tick_is_priced_at_its_own_tick():
    """A polled quote stamped at tick 0 can land after tick 1. It is priced at tick 0's
    spot, kept for that, not dropped; a quote whose tick never came is the control."""
    late = [_tick(R75, 0), _tick(R75, 1), _quote(CALL, 0, 0.40)]
    strategy, _ = _run(late)
    assert strategy.counts["priced"] == 1
    assert strategy.counts["no_spot"] == 0
    unmatched, none = _run([_tick(R75, 1), _tick(R75, 3), _quote(CALL, 2, 0.40)])
    assert unmatched.counts["no_spot"] == 1
    assert none == []


def test_a_contract_on_another_underlying_is_not_priced():
    """R_50 is a GBM index, but this desk is R_75's; the R_75 quote beside it
    is the control and is priced."""
    r50, r50_call = _underlying("R_50"), _contract("R_50")
    data = [_tick(r50, 0), _quote(r50_call, 0, 0.40), *_priced_at(1, 0.60)]
    strategy, orders = _run(data, instruments=[R75, CALL, r50, r50_call])
    assert strategy.counts["priced"] == 1
    assert [row[0] for row in strategy.seen] == ["R_75"]
    assert orders == []
