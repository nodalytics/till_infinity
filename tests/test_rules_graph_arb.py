"""`strategies/arb/graph_arb` driven through the production class on a simulated Binance
spot venue holding ADA, BTC and USDT, so the legs it sends are the orders the venue fills.

Each property is a pair of runs differing in one input: a planted ADABTC bid against a
fair one, firing on against off, a book that stays against one that moves before the
legs arrive.
"""

from __future__ import annotations

from decimal import Decimal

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


def _snapshot(inst, ms, bid, ask):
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
        ts_event=ts,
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
