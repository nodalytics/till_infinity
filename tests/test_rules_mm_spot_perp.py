"""`mm/spot_perp`: two books quoted as one inventory, driven through the
production class on a simulated venue holding a spot pair and its perpetual.

Each property is a pair of runs that differ in one setting, so a hedge that
never fired, a taker path that always fired or a tilt that ignores the
threshold each fail one side of the pair.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from nautilus_trader.model.enums import OrderSide, OrderType
from nautilus_trader.model.identifiers import InstrumentId

from till_infinity.strategies.mm._quoting import Top
from till_infinity.strategies.mm.spot_perp import (
    SpotPerp,
    SpotPerpConfig,
    crossing_cost,
    lean,
    per_8h,
    targets,
)

MID = 50_000.0
SIZE = Decimal("0.010")
T0 = 1_700_000_000
SPOT = InstrumentId.from_str("BTCUSDT.BINANCE")
PERP = InstrumentId.from_str("BTCUSDT-PERP.BINANCE")


# ------------------------------------------------------------------ arithmetic


def test_lean_is_zero_to_the_soft_limit_and_full_at_the_hard_one():
    """The passive hedge is a distance that grows with the excess; a step at
    `hedge_soft` would make the hedge a gate."""
    assert lean(1.0, 1.0, 3.0) == 0.0
    assert lean(2.0, 1.0, 3.0) == pytest.approx(0.5)
    assert lean(5.0, 1.0, 3.0) == 1.0


def test_funding_is_compared_per_eight_hours():
    """A 1-hour rate of 0.0001 is 0.0008 per 8 h. Comparing it raw against an
    8-hour threshold would turn the carry on eight times too late."""
    assert per_8h(0.0001, 60) == pytest.approx(0.0008)
    assert per_8h(0.0001, 480) == pytest.approx(0.0001)
    assert per_8h(0.0001, None) == pytest.approx(0.0001)


def test_carry_targets_need_positive_funding_past_the_threshold():
    """Long spot and short perp at zero net delta only above the threshold;
    at, below or negative - the controls - the book stays flat, because the
    reverse tilt would need short spot, which this rule does not take."""
    assert targets(True, 0.0002, 0.0001, 1.0) == (1.0, -1.0)
    assert targets(True, 0.0001, 0.0001, 1.0) == (0.0, 0.0)
    assert targets(True, -0.0005, 0.0001, 1.0) == (0.0, 0.0)
    assert targets(False, 0.0002, 0.0001, 1.0) == (0.0, 0.0)


def test_crossing_cost_is_half_the_touch_plus_the_taker_fee():
    """The cheaper leg is chosen on this, so a spot leg at 0.1% taker loses to a
    perp at 0.055% unless the perp touch is more than 9 bps wider."""
    at = Top(bid=99.9, ask=100.1, bid_size=1.0, ask_size=1.0)
    assert crossing_cost(at, 0.00055) == pytest.approx(0.001 + 0.00055)


# ------------------------------------------------------------------ engine


def _snapshot(inst, s, mid, spread, offset=0):
    from nautilus_trader.test_kit.stubs.data import TestDataStubs

    ts = (T0 + s) * 1_000_000_000 + offset
    digits = inst.price_precision
    return TestDataStubs.order_book_snapshot(
        inst,
        bid_price=round(mid - spread / 2, digits),
        ask_price=round(mid + spread / 2, digits),
        bid_size=2.0,
        ask_size=2.0,
        bid_levels=3,
        ask_levels=3,
        ts_event=ts,
        ts_init=ts,
    )


def _books(spot_mids, perp_mids):
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    spot = TestInstrumentProvider.btcusdt_binance()
    perp = TestInstrumentProvider.btcusdt_perp_binance()
    data = []
    for s, (a, b) in enumerate(zip(spot_mids, perp_mids, strict=True)):
        data.append(_snapshot(spot, s, a, 0.02))
        data.append(_snapshot(perp, s, b, 0.2, offset=1))
    return data


def _funding(s, rate, interval=480):
    from nautilus_trader.model.data import FundingRateUpdate

    ts = (T0 + s) * 1_000_000_000 + 2
    return FundingRateUpdate(PERP, Decimal(str(rate)), ts, ts, interval=interval)


def _run(strategy, data):
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import BTC, USDT
    from nautilus_trader.model.enums import AccountType, BookType, OmsType
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.objects import Money
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(log_level="ERROR"))
    )
    engine.add_venue(
        venue=Venue("BINANCE"),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=None,
        starting_balances=[Money(10_000_000, USDT), Money(10, BTC)],
        book_type=BookType.L2_MBP,
    )
    engine.add_instrument(TestInstrumentProvider.btcusdt_binance())
    engine.add_instrument(TestInstrumentProvider.btcusdt_perp_binance())
    engine.add_data(data)
    engine.add_strategy(strategy)
    engine.run()
    return engine


def _config(**fields):
    base = {
        "spot_id": SPOT,
        "perp_id": PERP,
        "trade_size": SIZE,
        "max_inventory": Decimal("0.100"),
        "hedge_soft": Decimal("0.010"),
        "hedge_hard": Decimal("0.040"),
        "quote_interval_seconds": 1,
        "close_positions_on_stop": False,
    }
    return SpotPerpConfig(**{**base, **fields})


def _delta_path(engine):
    """Net delta after each fill, coin units, in fill order across both legs."""
    fills = sorted((o for o in engine.cache.orders() if o.filled_qty > 0), key=lambda o: o.ts_last)
    running, path = Decimal(0), []
    for order in fills:
        running += order.filled_qty.as_decimal() * (1 if order.side == OrderSide.BUY else -1)
        path.append(running)
    return path


def _spot_sells_off(seconds=60):
    """Spot steps down 0.2% every 3 s after 10 still ones, filling every spot
    bid; the perp holds still, so nothing on it fills by itself."""
    spot = [MID] * 10
    for s in range(seconds - 10):
        spot.append(spot[-1] * 0.998 if s % 3 == 0 else spot[-1])
    return spot, [MID] * seconds


def test_a_spot_fill_burst_stays_inside_the_hard_limit_through_perp_hedges():
    """Every spot bid fills on the way down. Hedging, net delta must stay
    within `hedge_hard` plus the two quote sizes that can fill between two
    refreshes, and it gets there by trading the perp. The control, with
    hedging off, quotes the same books and must run past that bound -
    otherwise the burst was too small to test anything."""
    bound = Decimal("0.040") + 2 * SIZE
    hedged = SpotPerp(_config())
    engine = _run(hedged, _books(*_spot_sells_off()))
    path = _delta_path(engine)
    assert max(abs(d) for d in path) <= bound
    perp_sells = [
        o for o in engine.cache.orders() if o.instrument_id == PERP and o.side == OrderSide.SELL
    ]
    assert any(o.filled_qty > 0 for o in perp_sells), "the bound held without a hedge"

    control = SpotPerp(_config(hedging=False))
    engine = _run(control, _books(*_spot_sells_off()))
    assert max(abs(d) for d in _delta_path(engine)) > bound
    assert control.counts["taker_hedge"] == 0


def _perp_jumps(seconds=40):
    """Spot steps down once at 10 s, filling one bid, and then holds. The perp
    holds at the mid until 20 s and then jumps 15.0: that crosses an ask pulled
    most of the way to the touch (about 7.0 out) but not one at the plain
    half-spread (25.0 out)."""
    spot = [MID] * 10 + [MID * 0.998] * (seconds - 10)
    perp = [MID] * 20 + [MID + 15.0] * (seconds - 20)
    return spot, perp


def test_the_passive_hedge_fills_before_any_taker_order():
    """One spot fill puts delta past `hedge_soft` but inside `hedge_hard`:
    the perp ask must lean to the touch and fill as a maker, with no market
    order sent. The control sets `hedge_hard` at `hedge_soft`, so the same
    delta is at the hard limit and must go out as a taker hedge."""
    passive = SpotPerp(_config(hedge_soft=Decimal("0.005"), hedge_hard=Decimal("0.012")))
    engine = _run(passive, _books(*_perp_jumps()))
    perp_fills = [o for o in engine.cache.orders() if o.instrument_id == PERP and o.filled_qty > 0]
    assert perp_fills, "the leaned ask never filled"
    assert perp_fills[0].order_type == OrderType.LIMIT
    assert perp_fills[0].side == OrderSide.SELL
    assert not [o for o in engine.cache.orders() if o.order_type == OrderType.MARKET]
    assert passive.counts["passive_hedge"] > 0
    assert passive.taker_fees == 0.0

    taker = SpotPerp(_config(hedge_soft=Decimal("0.005"), hedge_hard=Decimal("0.005")))
    engine = _run(taker, _books(*_perp_jumps()))
    markets = [o for o in engine.cache.orders() if o.order_type == OrderType.MARKET]
    assert markets
    assert markets[0].instrument_id == PERP, "the perp is cheaper to cross at these fees"
    assert taker.counts["taker_hedge"] > 0
    assert taker.taker_fees > 0.0


def _last_limit(engine, instrument_id, side):
    orders = engine.cache.orders()
    return [o for o in orders if o.instrument_id == instrument_id and o.side == side][-1]


@pytest.mark.parametrize(
    ("rate", "tilted"),
    [(0.0003, True), (0.00005, False), (-0.0003, False)],
    ids=["above", "below", "negative"],
)
def test_the_carry_tilt_needs_funding_past_the_threshold(rate, tilted):
    """With the carry on and funding above 0.0001 per 8 h, the spot bid must
    rise toward the touch and the perp ask fall toward it - the book leans
    long spot, short perp. Below the threshold, and on negative funding, the
    quotes must stay centred on each leg's mid. The half-spread is set above
    the spot fee floor so the plain distance is the rule's own."""
    rule = SpotPerp(_config(carry=True, carry_size=Decimal("0.050"), half_spread=0.0015))
    data = _books([MID] * 30, [MID] * 30)
    engine = _run(rule, [*data, _funding(5, rate)])
    assert rule.rate_8h == pytest.approx(rate)
    plain = MID * 0.0015
    for leg, side in ((SPOT, OrderSide.BUY), (PERP, OrderSide.SELL)):
        distance = abs(float(_last_limit(engine, leg, side).price) - MID)
        if tilted:
            assert distance < plain - 1.0, f"{leg} did not lean toward the carry"
        else:
            assert distance == pytest.approx(plain, abs=0.2)


def test_spot_is_never_sold_short():
    """The rule's spot-shorting rule: no spot ask rests until spot is held,
    because the carry's reverse leg and a spot hedge both stop at zero rather
    than borrowing. The control is that an ask does appear once a spot bid
    has filled - otherwise the spot leg was simply one-sided."""
    rule = SpotPerp(_config(hedge_soft=Decimal("0.005"), hedge_hard=Decimal("0.012")))
    engine = _run(rule, _books(*_perp_jumps()))
    spot = [o for o in engine.cache.orders() if o.instrument_id == SPOT]
    first_fill = min(o.ts_last for o in spot if o.side == OrderSide.BUY and o.filled_qty > 0)
    asks = [o for o in spot if o.side == OrderSide.SELL]
    assert asks, "no spot ask after the spot bid filled"
    assert all(o.ts_init >= first_fill for o in asks)
    held = sum(o.filled_qty.as_decimal() * (1 if o.side == OrderSide.BUY else -1) for o in spot)
    assert held >= 0
