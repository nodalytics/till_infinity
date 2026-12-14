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
from nautilus_trader.common.actor import Actor
from nautilus_trader.config import ActorConfig, LoggingConfig
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.data import QuoteTick, TradeTick
from nautilus_trader.model.enums import AccountType, AggressorSide, OmsType, OrderSide
from nautilus_trader.model.identifiers import InstrumentId, TradeId, Venue
from nautilus_trader.model.objects import Money, Price, Quantity

from till_infinity.strategies.options._deriv_fair import (
    STEP_INDICES,
    YEAR_S,
    absolute,
    fair,
    step_fair,
    value_of,
)
from till_infinity.strategies.options.deriv_binary import (
    DerivBinary,
    DerivBinaryConfig,
    kelly_share,
)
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
    size = Quantity(1, underlying.size_precision)
    return TradeTick(
        underlying.id, Price(SPOT, 4), size, AggressorSide.NO_AGGRESSOR, TradeId(f"t{n}"),
        ts_event=ts, ts_init=ts + int(age_s * NS),
    )  # fmt: skip


def _run(data, *, desk="R_75", instruments=None, balance=10_000, venue_bids=None, **overrides):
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
    if venue_bids is not None:
        engine.add_actor(_Revaluer(strategy, venue_bids))
    engine.run()
    orders = list(engine.cache.orders(strategy_id=strategy.id))
    engine.dispose()
    return strategy, orders


class _Revaluer(Actor):
    """Stands in for the Deriv venue: once the rule holds a contract, publishes its value
    on `deriv.contract` as the adapter does, at the next contract quote, one bid per quote."""

    def __init__(self, strategy: DerivBinary, bids: list[float]) -> None:
        super().__init__(ActorConfig(component_id="Revaluer"))
        self.strategy = strategy
        self.bids = list(bids)

    def on_start(self) -> None:
        self.subscribe_quote_ticks(_contract().id)

    def on_quote_tick(self, tick: QuoteTick) -> None:
        held = self.cache.positions_open(strategy_id=self.strategy.id)
        if not held or not self.bids:
            return
        (position,) = held
        at = tick.ts_event // NS
        self.msgbus.publish(
            topic="deriv.contract",
            msg={
                "contract_id": 1,
                "position_id": position.id,
                "instrument_id": position.instrument_id,
                "strategy_id": self.strategy.id,
                "units": float(position.quantity),
                "stake": 3.0,
                "bid": self.bids.pop(0),
                "barrier": str(SPOT),
                "spot": SPOT,
                "spot_time": at,
                "expiry": at + 300,
                "sellable": True,
            },
        )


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
    assert strategy.counts["no_model"] == 1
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


def test_kelly_stakes_the_edge_over_the_odds_and_nothing_without_an_edge():
    """Bought at 0.40 per $1 that pays with probability 0.5: (0.5 - 0.4) / (1 - 0.4).
    A price at or above the probability is no bet; the controls are those two."""
    assert kelly_share(0.5, 0.40) == pytest.approx(1 / 6)
    assert kelly_share(0.5, 0.50) == 0.0
    assert kelly_share(0.5, 0.53) == 0.0


def test_kelly_sizing_stakes_a_fraction_of_the_kelly_share_of_equity():
    """$10,000 at a quarter Kelly on a 0.40 quote against fair 0.49954 is $414.74;
    `fixed` (the control) stakes `trade_size` whatever the edge."""
    edge = kelly_share(FAIR_RISE, 0.40)
    _, kelly = _run(_priced_at(0, 0.40), sizing="kelly", max_stake=Decimal("1000"))
    # FAIR_RISE is fair rounded to five places, so the stake is checked to the cent.
    assert float(kelly[0].init_event.quantity) == pytest.approx(0.25 * edge * 10_000, abs=0.01)
    _, fixed = _run(_priced_at(0, 0.40), trade_size=Decimal("3"))
    assert float(fixed[0].init_event.quantity) == 3.0


def test_kelly_sizing_respects_the_cap_and_skips_a_stake_below_the_venue_minimum():
    _, capped = _run(_priced_at(0, 0.40), sizing="kelly", max_stake=Decimal("5"))
    assert float(capped[0].init_event.quantity) == 5.0
    strategy, none = _run(_priced_at(0, 0.40), sizing="kelly", balance=2)
    assert none == []
    assert strategy.counts["below_min_stake"] == 1


def test_an_unknown_sizing_is_refused_at_configuration():
    with pytest.raises(ValueError, match="not one of"):
        DerivBinaryConfig(instrument_id=R75.id, sizing="martingale")


def test_a_held_contract_is_sold_back_when_deriv_bids_above_fair_by_the_margin():
    """Bought at 0.40; Deriv then bids 0.60 for a contract worth 0.4995 (ATM, 300 s),
    ten points over fair, so it is sold, once. A bid at fair is the control: held."""
    later = _priced_at(0, 0.40) + _priced_at(1, 0.60) + _priced_at(2, 0.60)
    strategy, orders = _run(later, sell_contracts=True, venue_bids=[0.60, 0.60])
    sells = [o for o in orders if o.side == OrderSide.SELL]
    assert len(sells) == 1
    assert sells[0].is_reduce_only
    assert strategy.counts["sold"] == 1
    gap = strategy.bids[0][-1]
    assert gap == pytest.approx(0.60 - FAIR_RISE, abs=1e-3)

    held, kept = _run(later, sell_contracts=True, venue_bids=[FAIR_RISE, FAIR_RISE])
    assert [o for o in kept if o.side == OrderSide.SELL] == []
    assert held.counts["held_priced"] == 2


def test_selling_off_still_records_the_bid_gap():
    """With `sell_contracts` off the bid is priced and kept, which is the margin study's
    sell-side data, and nothing is sold."""
    later = _priced_at(0, 0.40) + _priced_at(1, 0.60)
    strategy, orders = _run(later, venue_bids=[0.60], sell_contracts=False)
    assert [o for o in orders if o.side == OrderSide.SELL] == []
    assert strategy.counts["above_fair_bid"] == 1


# ------------------------------------------------------------------ step indices


def _step_paths(n_steps, n_paths=400_000, seed=7):
    """Up-moves in `n_steps` fair coin flips per path: what a step index does each second."""
    return np.random.default_rng(seed).binomial(n_steps, 0.5, size=n_paths)


@pytest.mark.parametrize(
    ("kind", "start_ticks"),
    [("CALL", 0), ("CALLE", 0), ("PUT", 0), ("PUTE", 0), ("CALL", -3), ("PUT", 2)],
)
def test_step_fair_value_matches_a_simulation_of_the_same_walk(kind, start_ticks):
    """A 61 s contract is 60 one-second steps of 0.1, the spot `start_ticks` steps from
    the barrier. The simulation counts a tie the way each contract does."""
    n, step, barrier = 60, 0.1, 1_000.0
    spot = barrier + start_ticks * step
    finish = start_ticks + 2 * _step_paths(n) - n  # in steps, relative to the barrier
    wins = {"CALL": finish > 0, "CALLE": finish >= 0, "PUT": finish < 0, "PUTE": finish <= 0}
    expected = wins[kind].mean()
    assert step_fair(kind, spot, barrier, step, n + 1) == pytest.approx(expected, abs=0.003)


def test_a_whole_minute_has_an_odd_step_count_so_rise_or_equal_is_a_coin():
    """Measured on three demo contracts: a 1 minute stpRNG contract runs 59 steps, entry
    one second after the start. 59 is odd, so no finish ties and CALL, CALLE, PUT and PUTE
    are all worth exactly 0.5 - Deriv quotes both rises at the same 0.512 for that reason.
    A 61 s contract (the control, 60 steps) ties C(60, 30) / 2^60 of the time."""
    for kind in ("CALL", "CALLE", "PUT", "PUTE"):
        assert step_fair(kind, 1_000.0, 1_000.0, 0.1, 60) == pytest.approx(0.5)
    tie = math.comb(60, 30) / 2**60
    call, calle = (step_fair(k, 1_000.0, 1_000.0, 0.1, 61) for k in ("CALL", "CALLE"))
    assert calle - call == pytest.approx(tie)
    assert call + step_fair("PUT", 1_000.0, 1_000.0, 0.1, 61) == pytest.approx(1 - tie)
    assert value_of("R_75", "CALL", 1_000.0, 60) == pytest.approx(0.5, abs=0.01)


def test_every_listed_step_index_is_priced_and_a_jump_index_is_not():
    for symbol in STEP_INDICES:
        assert 0.0 < value_of(symbol, "CALL", 1_000.0, 301) < 0.5
        assert value_of(symbol, "CALL", 1_000.0, 3_600) == pytest.approx(0.5)
    with pytest.raises(KeyError):
        value_of("JD75", "CALL", 1_000.0, 300)


def test_the_rule_buys_a_cheap_step_index_rise_and_prices_it_on_the_step_model():
    """stpRNG rise over 300 s is 299 steps, odd, so it is worth exactly 0.5; a 0.40
    quote is ten points under, so it buys."""
    stp, stp_call = _underlying("stpRNG"), _contract("stpRNG")
    data = [_tick(stp, 0), _quote(stp_call, 0, 0.40)]
    strategy, orders = _run(data, desk="stpRNG", instruments=[stp, stp_call])
    assert len(orders) == 1
    (_, kind, _, _, value, _) = strategy.seen[0]
    assert kind == "CALL"
    assert value == pytest.approx(step_fair("CALL", SPOT, SPOT, 0.1, 300))
    assert value == pytest.approx(0.5)


def test_an_overvalued_call_is_shorted_by_buying_its_complement_when_that_is_cheap():
    """CALL at 0.60 is ten points over fair: a short. Deriv sells nothing short, so the
    short is the PUT, and at 0.40 the PUT is under fair, so it is bought and tagged a
    short. With the PUT not listed (the control) the short is counted and nothing trades."""
    put = _contract(kind="PUT")
    both = [_tick(R75, 0), _quote(CALL, 0, 0.60), _quote(put, 0, 0.40)]
    strategy, orders = _run(both, instruments=[R75, CALL, put])
    (order,) = orders
    assert order.instrument_id == put.id
    assert order.tags == ["direction:short"]
    assert strategy.counts["overvalued"] == 1
    assert strategy.counts["no_complement"] == 0
    assert strategy.counts["bought_short"] == 1

    alone, none = _run([_tick(R75, 0), _quote(CALL, 0, 0.60)])
    assert none == []
    assert alone.counts["overvalued"] == 1
    assert alone.counts["no_complement"] == 1


def test_a_cheap_call_is_bought_and_tagged_long():
    _, (order,) = _run(_priced_at(0, 0.40))
    assert order.tags == ["direction:long"]


def test_deriv_binary_buys_and_sells_by_default():
    """Running the rule is the decision to trade it, so a node that lists it trades."""
    config = DerivBinaryConfig(instrument_id=R75.id)
    assert (config.buy_contracts, config.sell_contracts) == (True, True)


@pytest.mark.parametrize("symbol", ["1HZ15V", "1HZ30V", "1HZ90V", "R_10", "stpRNG5"])
def test_every_volatility_and_step_index_on_the_desk_is_priced(symbol):
    """The node lists these on tis; one the model did not know would be counted `no_model`
    and never traded."""
    assert 0.0 < value_of(symbol, "CALL", 1_000.0, 300) < 1.0


# ------------------------------------------------------------------ gold: estimated volatility


def _gold():
    xau = parse_deriv_symbol(
        {"underlying_symbol": "frxXAUUSD", "market": "commodities", "pip_size": 0.01}, VENUE
    )
    call = contract_instrument(ContractSpec.parse("frxXAUUSD:CALL:15m:+3"), VENUE, USD, T0)
    return xau, call


def _gold_walk(xau, n, sigma=0.15, seed=4):
    """`n` one-second gold ticks on a driftless walk at annual volatility `sigma`."""
    rng = np.random.default_rng(seed)
    step = sigma / math.sqrt(YEAR_S)
    prices = 3_700.0 * np.exp(np.cumsum(rng.normal(0.0, step, n)))
    size = Quantity(1, xau.size_precision)
    return [
        TradeTick(xau.id, Price(float(p), 2), size, AggressorSide.NO_AGGRESSOR, TradeId(f"g{i}"),
                  ts_event=T0 + i * NS, ts_init=T0 + i * NS)
        for i, p in enumerate(prices)
    ], prices  # fmt: skip


def test_gold_volatility_is_read_from_its_own_ticks():
    """A walk at 15% a year is estimated within a tenth; a session gap with a jump across
    it (the control) is not taken as a return, so it does not inflate the estimate."""
    xau, call = _gold()
    ticks, _ = _gold_walk(xau, 6_000)
    strategy, _ = _run(ticks, desk="frxXAUUSD", instruments=[xau, call])
    assert strategy.sigma() == pytest.approx(0.15, rel=0.1)
    early, _ = _run(ticks[:400], desk="frxXAUUSD", instruments=[xau, call])
    assert early.sigma() == pytest.approx(0.15, rel=0.15)
    gap = TradeTick(xau.id, Price(4_000.0, 2), Quantity(1, xau.size_precision),
                    AggressorSide.NO_AGGRESSOR, TradeId("gap"),
                    ts_event=T0 + 9_000 * NS, ts_init=T0 + 9_000 * NS)  # fmt: skip
    jumped, _ = _run([*ticks, gap], desk="frxXAUUSD", instruments=[xau, call])
    assert jumped.sigma() == pytest.approx(strategy.sigma(), rel=1e-6)


def test_a_cheap_gold_quote_is_priced_and_only_bought_once_trading_estimates_is_on():
    """Gold higher-than +3 over 15 minutes, quoted 15 points under the estimated fair: it
    is priced on the estimated volatility and logged, but not bought by default; with
    `trade_estimated` (the control) the same quote is bought."""
    xau, call = _gold()
    ticks, prices = _gold_walk(xau, 400)
    spot = float(Price(float(prices[-1]), 2))
    worth = fair("CALL", spot, 0.15, 900.0, spot + 3.0)
    quote = _quote(call, 399, max(0.01, worth - 0.15))
    held, none = _run([*ticks, quote], desk="frxXAUUSD", instruments=[xau, call])
    assert none == []
    assert held.counts["priced_estimated"] == 1
    assert held.counts["below_fair"] == 1
    _, bought = _run(
        [*ticks, quote], desk="frxXAUUSD", instruments=[xau, call], trade_estimated=True
    )
    assert len(bought) == 1


def test_gold_is_not_priced_until_its_volatility_has_warmed():
    xau, call = _gold()
    ticks, _ = _gold_walk(xau, 50)
    strategy, orders = _run(
        [*ticks, _quote(call, 49, 0.01)], desk="frxXAUUSD", instruments=[xau, call],
        trade_estimated=True,
    )  # fmt: skip
    assert orders == []
    assert strategy.counts["vol_warming"] == 1
