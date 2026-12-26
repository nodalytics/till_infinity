"""`strategies/arb/graph_arb` driven through the production class on a simulated Binance
spot venue holding ADA, BTC and USDT, so the legs it sends are the orders the venue fills.

Each property is a pair of runs differing in one input: a planted ADABTC bid against a
fair one, firing on against off, a book that stays against one that moves before the
legs arrive.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from nautilus_trader.model.identifiers import InstrumentId

from till_infinity.strategies.arb.graph_arb import GraphArb, GraphArbConfig

T0 = 1_700_000_000
ADAUSDT = "ADAUSDT.BINANCE"
ADABTC = "ADABTC.BINANCE"
BTCUSDT = "BTCUSDT.BINANCE"
#: ADA at 0.5000 USDT and BTC at 60,000 put ADABTC at 0.00000833; 0.00000845 is 1.4% rich.
FAIR = {ADAUSDT: (0.4999, 0.5001), ADABTC: (0.00000832, 0.00000834), BTCUSDT: (59_999.0, 60_001.0)}
RICH = (0.00000845, 0.00000847)


def _instruments():
    from nautilus_trader.test_kit.providers import TestInstrumentProvider as T

    return {ADAUSDT: T.adausdt_binance(), ADABTC: T.adabtc_binance(), BTCUSDT: T.btcusdt_binance()}


def _snapshot(inst, ms, bid, ask, lag_ms=0):
    from nautilus_trader.test_kit.stubs.data import TestDataStubs

    ts = T0 * 1_000_000_000 + ms * 1_000_000
    return TestDataStubs.order_book_snapshot(
        inst,
        bid_price=bid,
        ask_price=ask,
        bid_size=50_000.0 if inst.id.symbol.value.startswith("ADA") else 5.0,
        ask_size=50_000.0 if inst.id.symbol.value.startswith("ADA") else 5.0,
        bid_levels=3,
        ask_levels=3,
        ts_event=ts - lag_ms * 1_000_000,
        ts_init=ts,
    )


def _data(plant_at=None, revert_at=None, until=2_000):
    """Every book each 100 ms; ADABTC rich from `plant_at`, fair again from `revert_at`."""
    inst = _instruments()
    out = []
    for ms in range(0, until, 100):
        for name in (ADAUSDT, BTCUSDT, ADABTC):
            bid, ask = FAIR[name]
            rich = plant_at is not None and ms >= plant_at
            if name == ADABTC and rich and (revert_at is None or ms < revert_at):
                bid, ask = RICH
            out.append(_snapshot(inst[name], ms, bid, ask))
    if plant_at is not None and plant_at % 100:
        out.append(_snapshot(inst[ADABTC], plant_at, *RICH))
        # The simulated venue matches a delayed order on the next data point, so one lands
        # 10 ms after the plant, past the 5 ms the legs take.
        out.append(_snapshot(inst[ADAUSDT], plant_at + 10, *FAIR[ADAUSDT]))
    if revert_at is not None:
        out.extend(
            _snapshot(inst[ADABTC], ms, *FAIR[ADABTC]) for ms in range(revert_at, until, 100)
        )
    return sorted(out, key=lambda d: d.ts_init)


def _run(strategy, data, latency_ms=0):
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.backtest.models import LatencyModel
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import ADA, BTC, USDT
    from nautilus_trader.model.enums import AccountType, BookType, OmsType
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.objects import Money

    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(log_level="ERROR"))
    )
    engine.add_venue(
        venue=Venue("BINANCE"),
        oms_type=OmsType.NETTING,
        account_type=AccountType.CASH,
        base_currency=None,
        starting_balances=[Money(1_000, USDT), Money(1, BTC), Money(5_000, ADA)],
        book_type=BookType.L2_MBP,
        latency_model=LatencyModel(base_latency_nanos=latency_ms * 1_000_000)
        if latency_ms
        else None,
    )
    for inst in _instruments().values():
        engine.add_instrument(inst)
    engine.add_data(data)
    engine.add_strategy(strategy)
    engine.run()
    return engine


def _config(**over):
    base = {
        "instrument_id": InstrumentId.from_str(BTCUSDT),
        "markets": (ADAUSDT, ADABTC, BTCUSDT),
        "homes": ("USDT",),
        "fire": True,
        "fees": ("BINANCE=0.001",),
        "search_ms": 0,
        "min_notional": 11.0,
        "max_cycle_notional": 50.0,
        "latency_budget_ms": 300,
        "stale_ms": 500,
    }
    base.update(over)
    return GraphArbConfig(**base)


def _orders(engine):
    return sorted(engine.cache.orders(), key=lambda o: o.ts_init)


def _balance(engine, code):
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.objects import Currency

    return engine.cache.account_for_venue(Venue("BINANCE")).balance_total(Currency.from_str(code))


def test_a_planted_triangle_sends_three_ioc_legs_and_gains_usdt():
    """ADABTC 1.4% rich: buy ADA, sell it for BTC, sell the BTC. USDT rises and ADA and
    BTC end where they began, to a step."""
    strategy = GraphArb(_config())
    engine = _run(strategy, _data(plant_at=500, until=600))
    sent = _orders(engine)
    assert len(sent) == 3, [str(o) for o in sent]
    assert all(o.time_in_force.name == "IOC" for o in sent)
    assert all(o.is_closed and o.filled_qty > 0 for o in sent)
    assert _balance(engine, "USDT").as_decimal() > Decimal("1000")
    assert abs(_balance(engine, "ADA").as_decimal() - Decimal("5000")) < Decimal("1")
    assert abs(_balance(engine, "BTC").as_decimal() - Decimal("1")) < Decimal("0.0001")


def test_fair_books_send_nothing():
    """Control: the same run without the planted bid."""
    engine = _run(GraphArb(_config()), _data(plant_at=None, until=700))
    assert _orders(engine) == []


def test_fire_off_records_and_sends_nothing():
    """Off by default: the planted cycle is found, and no order leaves."""
    strategy = GraphArb(_config(fire=False))
    engine = _run(strategy, _data(plant_at=500, until=700))
    assert strategy.found > 0
    assert _orders(engine) == []


def test_a_stale_book_refuses_the_cycle():
    """ADAUSDT and BTCUSDT last quoted 1 s before the planted ADABTC: refused at a 500 ms
    limit, sent at 2,000 ms (control)."""
    inst = _instruments()
    data = [_snapshot(inst[n], 0, *FAIR[n]) for n in (ADAUSDT, BTCUSDT, ADABTC)]
    data.append(_snapshot(inst[ADABTC], 1_000, *RICH))
    assert _orders(_run(GraphArb(_config(stale_ms=500)), list(data))) == []
    assert len(_orders(_run(GraphArb(_config(stale_ms=2_000)), list(data)))) == 3


def test_a_leg_the_book_moved_away_from_is_unwound_back_to_usdt():
    """The legs arrive 5 ms after the decision; ADABTC is fair again 1 ms after it, so its
    IOC finds no bid and the ADA bought and the BTC sold are traded back. Control: with the
    book left rich, three legs and no unwind."""
    moved = _run(GraphArb(_config()), _data(plant_at=550, revert_at=551, until=900), 5)
    sent = _orders(moved)
    adabtc = [o for o in sent if str(o.instrument_id) == ADABTC]
    assert len(adabtc) == 1
    assert adabtc[0].filled_qty == 0
    unwinds = sent[3:]
    assert {str(o.instrument_id) for o in unwinds} == {ADAUSDT, BTCUSDT}
    assert all(o.filled_qty > 0 for o in unwinds)
    assert abs(_balance(moved, "ADA").as_decimal() - Decimal("5000")) < Decimal("1")
    assert abs(_balance(moved, "BTC").as_decimal() - Decimal("1")) < Decimal("0.00002")

    held = _run(GraphArb(_config()), _data(plant_at=550, revert_at=580, until=900), 5)
    assert len(_orders(held)) == 3


def _notional(order):
    return float(order.quantity) * float(order.price)


def test_the_first_cycle_is_a_minimum_size_probe_and_the_next_is_full_size():
    """No round trip is measured before the first order, so it goes at `min_notional`; its
    acknowledgement measures one, and the next cycle (control) is sized to the cap."""
    strategy = GraphArb(_config(min_notional=11.0, max_cycle_notional=50.0))
    engine = _run(strategy, _data(plant_at=500, until=700))
    first = [o for o in _orders(engine) if str(o.instrument_id) == ADAUSDT]
    assert len(first) >= 2
    assert _notional(first[0]) < 12.0
    assert _notional(first[1]) > 40.0


def test_legs_in_flight_past_the_deadline_are_kept_until_they_resolve():
    """The legs take 300 ms to reach the venue and the deadline is 100 ms: they are queried,
    not dropped, so the cycle settles on its fills and books their profit."""
    strategy = GraphArb(_config(unwind_deadline_ms=100))
    _run(strategy, _data(plant_at=550, revert_at=1_000, until=1_200), 300)
    assert strategy.settled
    assert strategy.settled[0] > 0
    assert strategy.risk.halted == ""


def test_legs_unresolved_past_the_halt_limit_halt_the_family():
    """2 s to the venue against a 500 ms limit halts; the 300 ms run above (control) does not."""
    strategy = GraphArb(_config(unwind_deadline_ms=100, inflight_halt_ms=500))
    _run(strategy, _data(plant_at=550, revert_at=580, until=3_000), 2_000)
    assert "unresolved" in strategy.risk.halted


def test_a_desk_that_stops_early_keeps_the_saved_halt():
    """One usable market stops the desk at start; the halt saved before is still there, and a
    desk with every market (control) restores it and sends nothing on a planted cycle."""
    from till_infinity.risk.arb.limits import Limits, Risk

    saved = Risk(Limits())
    saved.halt("3 losing cycles in a row")
    for markets, plant in (((ADAUSDT,), None), ((ADAUSDT, ADABTC, BTCUSDT), 500)):
        strategy = GraphArb(_config(markets=markets))
        engine = _run_with_cache(strategy, _data(plant_at=plant, until=600), saved.state())
        kept = Risk(Limits())
        kept.restore(engine.cache.get(strategy._key()))
        assert kept.halted == "3 losing cycles in a row"
        assert _orders(engine) == []


def _run_with_cache(strategy, data, state):
    """`_run`, with the risk state saved in the cache before the desk starts."""
    import functools

    original = strategy.on_start

    @functools.wraps(original)
    def seeded():
        strategy.cache.add(strategy._key(), state)
        original()

    strategy.on_start = seeded
    return _run(strategy, data)


def test_a_negative_feed_lag_is_clock_skew_and_admits_no_probe():
    """Exchange stamps 5 ms after our receipt: no round trip and no usable lag, so nothing is
    sent. The same books stamped 5 ms before receipt (control) send the probe."""
    inst = _instruments()

    def books(lag):
        out = [_snapshot(inst[n], 0, *FAIR[n], lag_ms=lag) for n in (ADAUSDT, BTCUSDT, ADABTC)]
        out.append(_snapshot(inst[ADABTC], 100, *RICH, lag_ms=lag))
        return out

    assert _orders(_run(GraphArb(_config()), books(-5))) == []
    assert len(_orders(_run(GraphArb(_config()), books(5)))) == 3


def test_an_unwind_that_cannot_fill_halts_on_the_residual_left():
    """The ADABTC leg misses and the unwind is limited 1% inside the touch, so it cannot
    fill: the ADA and BTC left are marked and halt the family. With the unwind 0.2% past
    the touch (control) it fills and nothing halts."""
    data = _data(plant_at=550, revert_at=551, until=900)
    stuck = GraphArb(_config(unwind_slip=-0.01, max_slippage=0.0))
    _run(stuck, list(data), 5)
    assert "residual" in stuck.risk.halted
    fine = GraphArb(_config(max_slippage=0.0))
    _run(fine, list(data), 5)
    assert fine.risk.halted == ""


def test_a_residual_halts_even_when_the_day_cap_fired_on_the_same_cycle():
    """With a day cap the missed leg's loss trips, the residual's halt is still set and
    outlives the day; the unwind that fills (control) leaves only the day halt."""
    data = _data(plant_at=550, revert_at=551, until=900)
    stuck = GraphArb(_config(unwind_slip=-0.01, max_slippage=0.0, daily_loss=0.001))
    _run(stuck, list(data), 5)
    assert "day loss" in stuck.risk.day_halt
    assert "residual" in stuck.risk.halted
    fine = GraphArb(_config(max_slippage=0.0, daily_loss=0.001))
    _run(fine, list(data), 5)
    assert "day loss" in fine.risk.day_halt
    assert fine.risk.halted == ""


def test_a_fill_after_its_cycle_settled_is_booked_and_halts():
    """A leg's fill arriving once its cycle is closed moves inventory nothing manages. An
    order this desk never sent (control) changes nothing."""

    class Fill:
        last_qty, last_px = 20.0, 0.5001

    strategy = GraphArb(_config())
    _run(strategy, _data(plant_at=500, until=600))
    before = strategy.risk.day_pnl
    strategy._late("O-not-ours", Fill())
    assert strategy.risk.halted == ""
    cid = next(c for c, leg in strategy.legs.items() if leg.market.id == ADAUSDT)
    strategy._late(cid, Fill())
    assert "after its cycle settled" in strategy.risk.halted
    ada = 20.0 * (1 - 0.001) * FAIR[ADAUSDT][0] * (1 - 0.001)
    assert strategy.risk.day_pnl == pytest.approx(before - 20.0 * 0.5001 + ada)


def test_a_late_fill_past_the_day_cap_stays_halted_into_the_next_day():
    """A stray 2,000 ADA buy marks below a 0.5 day cap, so both halts are set; at the next
    UTC day the day halt lifts and the stray fill's does not."""
    from till_infinity.risk.arb.limits import DAY_MS

    class Fill:
        last_qty, last_px = 2_000.0, 0.5001

    strategy = GraphArb(_config(daily_loss=0.5))
    _run(strategy, _data(plant_at=500, until=600))
    cid = next(c for c, leg in strategy.legs.items() if leg.market.id == ADAUSDT)
    strategy._late(cid, Fill())
    assert "day loss" in strategy.risk.reason
    tomorrow = (strategy.risk.day + 1) * DAY_MS + 1
    strategy.risk._roll(tomorrow)
    assert strategy.risk.day_halt == ""
    assert "after its cycle settled" in strategy.risk.reason


def test_orders_already_working_count_against_the_open_leg_cap():
    """One resting bid left from before plus three legs is four: refused at a cap of three,
    sent at four (control)."""
    from nautilus_trader.model.enums import OrderSide

    def with_resting(strategy):
        original = strategy.on_start

        def started():
            original()
            inst = _instruments()[ADAUSDT]
            strategy.submit_order(
                strategy.order_factory.limit(
                    inst.id, OrderSide.BUY, inst.make_qty(30), inst.make_price(0.4)
                )
            )

        strategy.on_start = started
        return strategy

    capped = _run(with_resting(GraphArb(_config(max_open_legs=3))), _data(plant_at=500, until=600))
    assert len(_orders(capped)) == 1
    roomy = _run(with_resting(GraphArb(_config(max_open_legs=4))), _data(plant_at=500, until=600))
    assert len(_orders(roomy)) == 4
