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
from nautilus_trader.model.identifiers import ClientId, InstrumentId

from till_infinity.strategies.options._deriv_fair import YEAR_S, absolute, fair
from till_infinity.strategies.options.deriv_binary import (
    DerivBinary,
    DerivBinaryConfig,
    DerivProposal,
)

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


def _proposal(n, quote, underlying="R_75", age_s=0.0, kind="CALL", barrier=None):
    """A proposal paying 10 for `quote * 10`, its spot `age_s` old when it arrives."""
    ts = T0 + n * NS
    return DerivProposal(
        f"p{n}", underlying, kind, SECONDS, round(quote * 10, 2), 10.0, SPOT,
        ts - int(age_s * NS), ts, barrier,
    )  # fmt: skip


def _run(proposals, **overrides):
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import USD
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.objects import Money
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(log_level="ERROR"))
    )
    engine.add_venue(
        venue=Venue("DERIV"),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=USD,
        starting_balances=[Money(10_000, USD)],
    )
    # A stand-in carrying the venue: no Deriv instrument type exists in this repository yet.
    engine.add_instrument(TestInstrumentProvider.default_fx_ccy("AUD/USD", Venue("DERIV")))
    from nautilus_trader.model.data import CustomData, DataType

    wrapped = [CustomData(DataType(DerivProposal), p) for p in proposals]
    engine.add_data(wrapped, client_id=ClientId("DERIV"))
    config = {
        "instrument_id": InstrumentId.from_str("AUD/USD.DERIV"),
        "underlyings": ("R_75", "JD75"),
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


def test_buys_only_a_quote_below_fair_by_the_margin_and_logs_every_quote():
    """Three quotes: 3 points over fair (what Deriv quoted R_75 at, 2026-12-13),
    1 point under (inside a 2-point margin) and 3 under. Only the last buys;
    all three are priced and kept, which is the data the margin study needs."""
    quotes = [FAIR_RISE + 0.03, FAIR_RISE - 0.01, FAIR_RISE - 0.03]
    strategy, orders = _run([_proposal(n, q) for n, q in enumerate(quotes)], max_open=5)
    assert strategy.counts["priced"] == 3
    assert len(strategy.seen) == 3
    assert [round(gap, 3) for *_, gap in strategy.seen] == [0.03, -0.01, -0.03]
    assert len(orders) == 1
    assert strategy.counts["bought"] == 1


def test_an_index_with_jumps_is_refused_and_a_gbm_index_is_not():
    """Jump 75 realises 1.322x its name (quant-research `deriving.md`), so GBM
    prices it wrong; the same cheap quote on R_75 is the control and buys."""
    strategy, orders = _run([_proposal(0, 0.40, underlying="JD75")])
    assert strategy.counts["not_gbm"] == 1
    assert orders == []
    control, bought = _run([_proposal(0, 0.40)])
    assert control.counts["priced"] == 1
    assert len(bought) == 1


def test_a_stale_proposal_is_not_priced():
    """A spot 30 s old against a 10 s limit is a stalled feed, not a cheap
    quote. The control is the same quote fresh."""
    strategy, orders = _run([_proposal(0, 0.40, age_s=30.0)])
    assert strategy.counts["stale"] == 1
    assert orders == []
    control, bought = _run([_proposal(0, 0.40, age_s=1.0)])
    assert len(bought) == 1
    assert control.counts["stale"] == 0


def test_the_open_contract_cap_refuses_a_second_buy_while_the_first_runs():
    """Two cheap quotes a second apart on 300 s contracts: at `max_open` 1 the
    second is refused, at 2 (the control) both buy."""
    cheap = [_proposal(0, 0.40), _proposal(1, 0.40)]
    strategy, orders = _run(cheap, max_open=1)
    assert len(orders) == 1
    assert strategy.counts["capped"] == 1
    _, both = _run(cheap, max_open=2)
    assert len(both) == 2


def test_stake_is_the_flat_trade_size():
    strategy, orders = _run([_proposal(0, 0.40)], trade_size=Decimal("3"))
    assert float(orders[0].quantity) == 3.0
    assert strategy.counts["bought"] == 1


def test_a_proposal_on_a_symbol_this_desk_does_not_trade_is_ignored():
    """R_50 is a GBM index, but not one this desk was given; the R_75 quote
    beside it is the control and is priced."""
    strategy, orders = _run([_proposal(0, 0.40, underlying="R_50"), _proposal(1, 0.60)])
    assert strategy.counts["priced"] == 1
    assert [row[0] for row in strategy.seen] == ["R_75"]
    assert orders == []
