"""The market-making rules in `strategies/mm/`: their quote arithmetic, and the
production classes driven on a simulated L2 book.

A market maker that quotes the wrong side, crosses the book or keeps buying
past its bound raises nothing - it fills, and the fills read as activity. So
each property is asserted through the rule, with a control that shows it fires.
"""

from __future__ import annotations

import itertools
import math
import random
from decimal import Decimal

import numpy as np
import pytest
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.enums import (
    AggressorSide,
    LiquiditySide,
    OrderSide,
    OrderStatus,
    OrderType,
)
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import InstrumentId

from till_infinity.strategies.mm import (
    avellaneda_stoikov,
    flow_guard,
    glft,
    lifted_shift,
    microprice,
)
from till_infinity.strategies.mm._quoting import (
    MidVolatility,
    Quote,
    Top,
    TradeFlow,
    on_grid,
)
from till_infinity.strategies.mm.avellaneda_stoikov import (
    AvellanedaStoikov,
    AvellanedaStoikovConfig,
)
from till_infinity.strategies.mm.flow_guard import FlowGuard, FlowGuardConfig
from till_infinity.strategies.mm.glft import Glft, GlftConfig
from till_infinity.strategies.mm.lifted_shift import LiftedShift, LiftedShiftConfig, TapeShift
from till_infinity.strategies.mm.microprice import Microprice, MicropriceConfig
from till_infinity.strategies.mm.stacked import Stacked, StackedConfig

MID = 50_000.0
TICK = 0.1
SIZE = Decimal("0.010")
BOUND = Decimal("0.030")
T0 = 1_700_000_000


@pytest.fixture(autouse=True)
def _unphased(monkeypatch):
    """These scenarios are timed to the second a snapshot lands, so each desk's timer fires on
    those seconds; `test_mm_amend_rate.py` covers the phase."""
    from till_infinity.strategies.mm import _quoting

    monkeypatch.setattr(_quoting, "phase_ns", lambda strategy, interval_ns: 0)


# ------------------------------------------------------------------ arithmetic


def test_avellaneda_stoikov_flat_inventory_quotes_symmetrically():
    """The control for the skew below: at q = 0 the reservation price is the
    mid, so any asymmetry here would be a skew the model does not have."""
    bid, ask = avellaneda_stoikov.quotes(MID, 0.0, 1e-8, 30.0, 2000.0, 300.0)
    assert MID - bid == pytest.approx(ask - MID)
    assert bid < MID < ask


@pytest.mark.parametrize("q", [2.0, -2.0])
def test_avellaneda_stoikov_moves_both_quotes_against_inventory(q):
    """Long must lower both quotes, short raise them, and the spread must not
    move with inventory. A sign error here buys more the longer it gets."""
    flat = avellaneda_stoikov.quotes(MID, 0.0, 1e-6, 30.0, 2000.0, 300.0)
    held = avellaneda_stoikov.quotes(MID, q, 1e-6, 30.0, 2000.0, 300.0)
    direction = -1 if q > 0 else 1
    assert (held[0] - flat[0]) * direction > 0
    assert (held[1] - flat[1]) * direction > 0
    assert held[1] - held[0] == pytest.approx(flat[1] - flat[0])


def test_avellaneda_stoikov_widens_with_variance():
    calm = avellaneda_stoikov.quotes(MID, 0.0, 1e-8, 30.0, 2000.0, 300.0)
    wild = avellaneda_stoikov.quotes(MID, 0.0, 1e-6, 30.0, 2000.0, 300.0)
    assert wild[1] - wild[0] > calm[1] - calm[0]


def test_glft_flat_inventory_quotes_symmetrically():
    below, above = glft.distances(0.0, 1e-8, 30.0, 2000.0, 1.0)
    assert below == pytest.approx(above)
    assert below > 0


@pytest.mark.parametrize("q", [1.0, 3.0, -1.0, -3.0])
def test_glft_skews_each_side_by_inventory_and_keeps_the_total(q):
    """Long pushes the bid away and pulls the ask in; the total spread is
    `2 base + step` whatever q is - the closed form's own property, so a
    drifting total means the coefficients `(2q +/- 1)/2` were mistyped."""
    flat = glft.distances(0.0, 1e-7, 30.0, 2000.0, 1.0)
    below, above = glft.distances(q, 1e-7, 30.0, 2000.0, 1.0)
    if q > 0:
        assert below > flat[0]
        assert above < flat[1]
    else:
        assert below < flat[0]
        assert above > flat[1]
    assert below + above == pytest.approx(sum(flat))


def test_microprice_is_the_mid_on_a_balanced_book():
    at = Top(bid=MID - 0.5, ask=MID + 0.5, bid_size=3.0, ask_size=3.0)
    assert microprice.fair(at, 1.0) == pytest.approx(MID)


def test_microprice_leans_toward_the_heavier_side_and_stays_inside_the_touch():
    """A bid-heavy book predicts an up-tick, so the fair price sits above the
    mid; at lean 1 it never leaves the touch. `lean = 0` is the mid control."""
    heavy = Top(bid=MID - 0.5, ask=MID + 0.5, bid_size=9.0, ask_size=1.0)
    assert MID < microprice.fair(heavy, 1.0) <= heavy.ask
    assert microprice.fair(heavy, 0.0) == pytest.approx(MID)
    light = Top(bid=MID - 0.5, ask=MID + 0.5, bid_size=1.0, ask_size=9.0)
    assert light.bid <= microprice.fair(light, 1.0) < MID


def test_microprice_inventory_moves_the_centre_and_not_the_width():
    flat = microprice.quotes(MID, 0.0005, 0.0, 0.5)
    long = microprice.quotes(MID, 0.0005, 1.0, 0.5)
    assert MID - flat[0] == pytest.approx(flat[1] - MID)
    assert long[0] < flat[0]
    assert long[1] < flat[1]
    assert long[1] - long[0] == pytest.approx(flat[1] - flat[0])


def _halves(variance=1e-8, flow=0.0):
    return flow_guard.half_spreads(variance, 5.0, flow, floor=0.0002, multiplier=2.0, widening=2.0)


def test_flow_guard_is_symmetric_on_a_balanced_tape():
    bid, ask = _halves(flow=0.0)
    assert bid == pytest.approx(ask)


@pytest.mark.parametrize("flow", [1.0, -1.0])
def test_flow_guard_widens_only_the_side_the_flow_hits(flow):
    """Buyers lifting the ask make the ask the side being picked off, so it
    widens and the bid does not. A distance, not a pause: both sides still
    quote, and a mirrored sign would widen the safe side instead."""
    calm_bid, calm_ask = _halves()
    bid, ask = _halves(flow=flow)
    hit, safe = (ask, bid) if flow > 0 else (bid, ask)
    assert hit == pytest.approx(3.0 * calm_ask)
    assert safe == pytest.approx(calm_bid)


def test_flow_guard_widens_with_volatility_above_its_floor():
    """At zero variance the floor binds - the control - and a larger variance
    must widen both halves past it."""
    floor = _halves(variance=0.0)
    assert floor == (0.0002, 0.0002)
    wide = _halves(variance=1e-6)
    assert wide[0] > floor[0]
    assert wide[1] > floor[1]


# ------------------------------------------------------------------ the grid


def test_the_grid_rounds_away_from_the_mid():
    """Rounding toward the mid would quote a tick tighter than the model
    asked; this rounding only ever gives the price away."""
    at = Top(bid=MID - 5.0, ask=MID + 5.0, bid_size=1.0, ask_size=1.0)
    quote = on_grid(Quote(MID - 1.27, MID + 1.21), TICK, at)
    assert quote.bid == pytest.approx(MID - 1.3)
    assert quote.ask == pytest.approx(MID + 1.3)


def test_the_grid_never_crosses_the_touch():
    """A model quote through the far touch is clamped a tick inside it, where
    a post-only order rests; unclamped it would be rejected or take."""
    at = Top(bid=MID - 0.5, ask=MID + 0.5, bid_size=1.0, ask_size=1.0)
    quote = on_grid(Quote(MID + 3.0, MID + 9.0), TICK, at)
    assert quote.bid == pytest.approx(at.ask - TICK)
    assert quote.ask == pytest.approx(MID + 9.0)
    quote = on_grid(Quote(MID - 9.0, MID - 3.0), TICK, at)
    assert quote.ask == pytest.approx(at.bid + TICK)


# ------------------------------------------------------------------ scales


def _walk(price: float, sigma: float, seconds: int, step: float, seed: int = 7):
    rng = random.Random(seed)
    out, t = [], 0.0
    while t < seconds:
        out.append((int((T0 + t) * 1e9), price))
        price *= math.exp(rng.gauss(0.0, sigma * math.sqrt(step)))
        t += step
    return out


@pytest.mark.parametrize("step", [1.0, 0.25])
def test_mid_volatility_reads_variance_per_second_in_fractions(step):
    """Planted sigma 2e-4 per root-second at BTC scale must come back as about
    4e-8 per second whether mids arrive every second or four times faster:
    the gap filter holds the sampling at one second, and the units are
    fractions of price, not price."""
    vol = MidVolatility(window=1500, min_gap_seconds=1.0)
    for ts, mid in _walk(60_000.0, 2e-4, 2000, step):
        vol.update(ts, mid)
    assert vol.initialized
    assert vol.variance == pytest.approx(4e-8, rel=0.15)


def test_mid_volatility_is_the_same_at_any_price_level():
    """The same returns at 1.1 and at 60,000 must read the same: a variance in
    price units would differ by 3e9 and every spread built on it would be dead."""
    reads = []
    for level in (1.1, 60_000.0):
        vol = MidVolatility(window=300, min_gap_seconds=1.0)
        for ts, mid in _walk(level, 2e-4, 400, 1.0, seed=3):
            vol.update(ts, mid)
        reads.append(vol.variance)
    assert reads[0] == pytest.approx(reads[1], rel=1e-9)


def _tick(side: AggressorSide, size: float = 1.0, n: int = 0):
    from nautilus_trader.test_kit.providers import TestInstrumentProvider
    from nautilus_trader.test_kit.stubs.data import TestDataStubs

    return TestDataStubs.trade_tick(
        TestInstrumentProvider.btcusdt_perp_binance(),
        price=MID,
        size=size,
        aggressor_side=side,
        trade_id=str(n),
    )


def test_trade_flow_reads_minus_one_to_plus_one_by_aggressor():
    """Driven through `handle_trade_tick`, the hook registration uses: a tape of
    buyers reads +1, sellers -1, and an even tape 0."""
    for side, want in ((AggressorSide.BUYER, 1.0), (AggressorSide.SELLER, -1.0)):
        flow = TradeFlow(window=10)
        for n in range(10):
            flow.handle_trade_tick(_tick(side, n=n))
        assert flow.initialized
        assert flow.value == pytest.approx(want)
    even = TradeFlow(window=10)
    for n in range(10):
        even.handle_trade_tick(_tick(AggressorSide.BUYER if n % 2 else AggressorSide.SELLER, n=n))
    assert even.value == pytest.approx(0.0)


def test_trade_flow_weights_by_size_and_stays_in_range():
    rng = random.Random(5)
    flow = TradeFlow(window=50)
    for n in range(500):
        side = AggressorSide.BUYER if rng.random() < 0.7 else AggressorSide.SELLER
        flow.handle_trade_tick(_tick(side, size=rng.uniform(0.001, 3.0), n=n))
        assert -1.0 <= flow.value <= 1.0
    assert flow.value > 0
    one = TradeFlow(window=2)
    one.handle_trade_tick(_tick(AggressorSide.BUYER, size=3.0, n=1))
    one.handle_trade_tick(_tick(AggressorSide.SELLER, size=1.0, n=2))
    assert one.value == pytest.approx(0.5)


# ------------------------------------------------------------------ the engine


def _configs(instrument="BTCUSDT-PERP.BINANCE"):
    common = {
        "instrument_id": InstrumentId.from_str(instrument),
        "trade_size": SIZE,
        "max_inventory": BOUND,
        "quote_interval_seconds": 2,
        "close_positions_on_stop": False,
    }
    vol = {"vol_window": 5, "vol_sample_seconds": 1.0}
    return {
        "avellaneda_stoikov": (
            AvellanedaStoikov,
            AvellanedaStoikovConfig(**common, **vol, horizon_seconds=1.0),
        ),
        "glft": (Glft, GlftConfig(**common, **vol)),
        "microprice": (Microprice, MicropriceConfig(**common)),
        "flow_guard": (
            FlowGuard,
            FlowGuardConfig(**common, **vol, vol_multiplier=0.5, flow_window=6),
        ),
        "lifted_shift": (
            LiftedShift,
            LiftedShiftConfig(**common, **vol, vol_multiplier=0.5, tape_window=8, landmarks=8),
        ),
        # The fair value and the tape layers on; Kelly sizes have their own
        # tests, since the bound test needs fills of `trade_size`.
        "stacked": (
            Stacked,
            StackedConfig(
                **common, **vol, horizon_seconds=1.0, fair="ou", ou_window=8, flow="hawkes"
            ),
        ),
    }


RULES = sorted(_configs())


def _book(mids, bid_size=2.0, ask_size=2.0, trades=None, spread=0.2, inst=None):
    """One snapshot a second at each mid, and optional trade ticks at the mid.

    `trades(s)` gives an aggressor side, or a (side, size) pair; a bare side trades 0.5.
    """
    from nautilus_trader.test_kit.providers import TestInstrumentProvider
    from nautilus_trader.test_kit.stubs.data import TestDataStubs

    inst = inst or TestInstrumentProvider.btcusdt_perp_binance()
    data = []
    for s, mid in enumerate(mids):
        ts = (T0 + s) * 1_000_000_000
        data.append(
            TestDataStubs.order_book_snapshot(
                inst,
                bid_price=round(mid - spread / 2, 1),
                ask_price=round(mid + spread / 2, 1),
                bid_size=bid_size,
                ask_size=ask_size,
                bid_levels=3,
                ask_levels=3,
                ts_event=ts,
                ts_init=ts,
            )
        )
        if trades is not None:
            side, size = trades(s) if isinstance(trades(s), tuple) else (trades(s), 0.5)
            data.append(
                TestDataStubs.trade_tick(
                    inst,
                    price=round(mid, 1),
                    size=size,
                    aggressor_side=side,
                    trade_id=f"t{s}",
                    ts_event=ts + 1,
                    ts_init=ts + 1,
                )
            )
    return data


def _run_all(strategies, data):
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import USDT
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
        starting_balances=[Money(10_000_000, USDT)],
        book_type=BookType.L2_MBP,
    )
    engine.add_instrument(TestInstrumentProvider.btcusdt_perp_binance())
    engine.add_data(data)
    for one in strategies:
        engine.add_strategy(one)
    engine.run()
    return engine


def _run(strategy, data):
    return _run_all([strategy], data)


def _wiggle(seconds: int) -> list[float]:
    """A flat mid with a 1.0 alternation, so a variance estimate warms and is not zero."""
    return [MID + (0.5 if s % 2 else -0.5) for s in range(seconds)]


@pytest.mark.parametrize("rule", RULES)
def test_quotes_rest_on_both_sides_and_never_cross(rule):
    """On a still book every bid must sit below the ask touch and every ask
    above the bid touch, nothing may be rejected - post-only rejects a crossing
    order - and both sides must have quoted, or the first two are vacuous."""
    cls, config = _configs()[rule]
    strategy = cls(config)
    engine = _run(strategy, _book(_wiggle(60)))
    orders = engine.cache.orders()
    buys = [o for o in orders if o.side == OrderSide.BUY]
    sells = [o for o in orders if o.side == OrderSide.SELL]
    assert buys, f"{rule} quoted no bids"
    assert sells, f"{rule} quoted no asks"
    top_ask, top_bid = MID + 0.5 + 0.1, MID - 0.5 - 0.1
    assert all(float(o.price) < top_ask for o in buys)
    assert all(float(o.price) > top_bid for o in sells)
    assert not [o for o in orders if o.status == OrderStatus.REJECTED]
    assert not [o for o in orders if o.filled_qty > 0], "a resting quote on a still book filled"


@pytest.mark.parametrize("rule", RULES)
def test_a_side_never_has_two_working_orders(rule):
    """A replacement goes in only after the cancel is confirmed. Two working
    orders on one side can both fill, which is how `max_inventory` is breached
    by exactly one quote size without any check ever reading false."""
    cls, config = _configs()[rule]
    drift = [mid + 2.0 * s for s, mid in enumerate(_wiggle(60))]
    engine = _run(cls(config), _book(drift))
    assert not [o for o in engine.cache.orders() if o.filled_qty > 0]
    for side in (OrderSide.BUY, OrderSide.SELL):
        orders = sorted(
            (o for o in engine.cache.orders() if o.side == side), key=lambda o: o.ts_init
        )
        assert len(orders) > 3, f"{rule} replaced too rarely for this to test anything"
        for before, after in itertools.pairwise(orders):
            assert after.ts_init >= before.ts_last, (
                f"{rule}: {after.client_order_id} went in before {before.client_order_id} closed"
            )


def _trend(direction: int) -> list[float]:
    """Twenty still seconds, then a 1% step every four seconds - enough to
    trade through any of these quotes."""
    mids = _wiggle(20)
    for s in range(48):
        mids.append(mids[-1] * (1 + direction * 0.01) if s % 4 == 0 else mids[-1])
    return mids


@pytest.mark.parametrize("rule", RULES)
@pytest.mark.parametrize("direction", [-1, 1], ids=["falling", "rising"])
def test_the_bound_stops_the_side_that_would_breach_it(rule, direction):
    """A falling market fills every bid; the rule must stop bidding at
    `max_inventory` and hold there. The control is that it did fill up to the
    bound - a rule that never filled would pass the cap trivially. Rising is
    the mirror, for the ask."""
    cls, config = _configs()[rule]
    strategy = cls(config)
    engine = _run(strategy, _book(_trend(direction)))
    side = OrderSide.BUY if direction < 0 else OrderSide.SELL
    fills = sorted((o for o in engine.cache.orders() if o.filled_qty > 0), key=lambda o: o.ts_last)
    running, peak = Decimal(0), Decimal(0)
    for order in fills:
        running += order.filled_qty.as_decimal() * (1 if order.side == OrderSide.BUY else -1)
        peak = max(peak, abs(running))
    assert peak <= BOUND, f"{rule} reached {peak} against a bound of {BOUND}"
    assert abs(engine.portfolio.net_position(config.instrument_id)) == BOUND, (
        f"{rule} never filled to the bound, so the cap was not exercised"
    )
    assert all(o.side == side for o in fills)
    key = "bid_at_limit" if side == OrderSide.BUY else "ask_at_limit"
    assert strategy.counts[key] > 0


def test_microprice_centres_its_quotes_above_the_mid_on_a_bid_heavy_book():
    """Through the class: a 9:1 bid-heavy book 10.0 wide must lift both quotes'
    centre by 0.4 x 10.0 above the mid, and the balanced control must centre on it."""
    centres = {}
    for name, (bids, asks) in {"heavy": (9.0, 1.0), "balanced": (2.0, 2.0)}.items():
        config = _configs()["microprice"][1]
        book = _book([MID] * 30, bid_size=bids, ask_size=asks, spread=10.0)
        engine = _run(Microprice(config), book)
        buys = [float(o.price) for o in engine.cache.orders() if o.side == OrderSide.BUY]
        sells = [float(o.price) for o in engine.cache.orders() if o.side == OrderSide.SELL]
        centres[name] = (buys[-1] + sells[-1]) / 2
    assert centres["balanced"] == pytest.approx(MID, abs=TICK)
    assert centres["heavy"] == pytest.approx(MID + 4.0, abs=TICK)


@pytest.mark.parametrize(
    ("tape", "wider"),
    [
        (lambda s: AggressorSide.BUYER, "ask"),
        (lambda s: AggressorSide.SELLER, "bid"),
        (lambda s: AggressorSide.BUYER if s % 2 else AggressorSide.SELLER, None),
    ],
    ids=["buyers", "sellers", "even"],
)
def test_flow_guard_widens_the_side_its_registered_flow_reads(tape, wider):
    """Through the registered indicator: a tape of buyers must leave the ask
    further from the mid than the bid, sellers the mirror, and an even tape -
    the control - neither. A registration that never reached the indicator
    would read even on all three."""
    config = _configs()["flow_guard"][1]
    engine = _run(FlowGuard(config), _book([MID] * 30, trades=tape))
    orders = engine.cache.orders()
    bid = next(float(o.price) for o in reversed(orders) if o.side == OrderSide.BUY)
    ask = next(float(o.price) for o in reversed(orders) if o.side == OrderSide.SELL)
    below, above = MID - bid, ask - MID
    if wider == "ask":
        assert above > below + TICK
    elif wider == "bid":
        assert below > above + TICK
    else:
        assert above == pytest.approx(below, abs=TICK)


def test_each_rule_reads_its_own_inventory_not_the_instruments():
    """Two rules on one instrument: each must fill to its own bound. Reading
    the instrument's net position, the second would stop at the first's fills
    and skew on a position it does not hold."""
    config = _configs()["microprice"][1]
    first = Microprice(config)
    second = Microprice(MicropriceConfig(**{**config.dict(), "order_id_tag": "002"}))
    engine = _run_all([first, second], _book(_trend(-1)))
    for strategy in (first, second):
        held = sum(
            o.filled_qty.as_decimal()
            for o in engine.cache.orders(strategy_id=strategy.id)
            if o.side == OrderSide.BUY
        )
        assert held == BOUND, f"{strategy.id} filled {held}"


def test_inventory_skew_keeps_quoting_after_its_first_fill_and_tightens_the_ask():
    """`inventory_skew` read `Position.signed_qty`, a float, as a Quantity: the
    first timer after a fill raised and a backtest stopped there. Long, it must
    keep quoting and pull its ask closer to the mid than its bid."""
    from till_infinity.strategies.mm.inventory_skew import InventorySkew, InventorySkewConfig

    config = InventorySkewConfig(
        instrument_id=InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        trade_size=SIZE,
        spread_pct=Decimal("0.001"),
        inventory_threshold=BOUND,
        quote_interval_seconds=2,
        fee_margin=0.0,
        close_positions_on_stop=False,
    )
    mids = _wiggle(10) + [MID * 0.99] * 2 + [MID * 0.99] * 10
    engine = _run(InventorySkew(config), _book(mids))
    orders = sorted(engine.cache.orders(), key=lambda o: o.ts_init)
    first = next(o for o in orders if o.filled_qty > 0)
    after = [o for o in orders if o.ts_init >= first.ts_last and o is not first]
    assert after, "nothing was quoted after the first fill"
    bid = next(float(o.price) for o in reversed(after) if o.side == OrderSide.BUY)
    ask = next(float(o.price) for o in reversed(after) if o.side == OrderSide.SELL)
    mid = MID * 0.99
    assert ask - mid < mid - bid


# ------------------------------------------------------------------ inventory_skew


def _skew_config(**fields):
    from till_infinity.strategies.mm.inventory_skew import InventorySkewConfig

    base = {
        "instrument_id": InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        "trade_size": SIZE,
        "spread_pct": Decimal("0.001"),
        "inventory_threshold": BOUND,
        "quote_interval_seconds": 2,
        "fee_margin": 0.0,
        "close_positions_on_stop": False,
    }
    return InventorySkewConfig(**{**base, **fields})


def _peak(engine) -> Decimal:
    fills = sorted((o for o in engine.cache.orders() if o.filled_qty > 0), key=lambda o: o.ts_last)
    running, peak = Decimal(0), Decimal(0)
    for order in fills:
        running += order.filled_qty.as_decimal() * (1 if order.side == OrderSide.BUY else -1)
        peak = max(peak, abs(running))
    return peak


@pytest.mark.parametrize(
    ("fields", "limit"),
    [({"max_inventory": Decimal("0.020")}, Decimal("0.020")), ({}, BOUND + SIZE)],
    ids=["explicit", "default"],
)
def test_inventory_skew_stops_bidding_at_its_inventory_limit(fields, limit):
    """`inventory_threshold` only scales the skew, so a falling market bought
    without end. The limit must hold the position at `max_inventory`, or at
    one quote past the threshold by default. The control is that fills reached
    it: bids below the limit still went out and filled. The loss limit, which would close
    the position, is off."""
    from till_infinity.strategies.mm.inventory_skew import InventorySkew

    config = _skew_config(loss_limit_fraction=None, **fields)
    engine = _run(InventorySkew(config), _book(_trend(-1)))
    assert _peak(engine) == limit


def test_inventory_skew_rounds_its_quotes_away_from_the_mid():
    """At this spread the model bid is 49,974.75 and the ask 50,025.25. Rounding
    to precision quoted 49,974.8 and 50,025.2 - each a fraction of a tick
    tighter than asked. The grid floors the bid and ceils the ask."""
    from till_infinity.strategies.mm.inventory_skew import InventorySkew

    config = _skew_config(spread_pct=Decimal("0.00101"))
    engine = _run(InventorySkew(config), _book([MID] * 10))
    buys = {str(o.price) for o in engine.cache.orders() if o.side == OrderSide.BUY}
    sells = {str(o.price) for o in engine.cache.orders() if o.side == OrderSide.SELL}
    assert buys == {"49974.7"}
    assert sells == {"50025.3"}


def _watched():
    """The production class, recording how many orders already work a side
    each time it submits one. It observes; it changes nothing."""
    from till_infinity.strategies.mm.inventory_skew import InventorySkew

    class Watched(InventorySkew):
        def submit_order(self, order, *args, **kwargs):
            sid, side = self.id, order.side
            open_ = self.cache.orders_open(strategy_id=sid, side=side)
            inflight = self.cache.orders_inflight(strategy_id=sid, side=side)
            self.beside.append(len({o.client_order_id for o in open_ + inflight}))
            super().submit_order(order, *args, **kwargs)

    strategy = Watched(_skew_config())
    strategy.beside = []
    return strategy


def test_inventory_skew_replaces_a_quote_only_after_its_cancel_is_confirmed():
    """Cancelling and submitting in one step left the old order working beside
    the new one - both can fill. Every submit must find its side empty, and
    the control is that a confirmed cancel did lead to a replacement."""
    strategy = _watched()
    drift = [mid + 2.0 * s for s, mid in enumerate(_wiggle(60))]
    engine = _run(strategy, _book(drift))
    canceled = [o for o in engine.cache.orders() if o.status == OrderStatus.CANCELED]
    assert len(strategy.beside) > 6, "too few replacements for this to test anything"
    assert canceled, "no quote was ever replaced"
    assert set(strategy.beside) == {0}


def test_inventory_skew_contains_an_error_in_its_quote_timer():
    """The timer callback was unguarded: one exception there stopped the whole
    backtest engine, and on a node every rule with it. Guarded, the run
    completes, and the book handler - guarded already - is the control."""
    from till_infinity.strategies.mm.inventory_skew import InventorySkew

    class Broken(InventorySkew):
        def _get_position(self):
            raise RuntimeError("planted")

    strategy = Broken(_skew_config())
    engine = _run(strategy, _book(_wiggle(10)))
    assert engine.cache.orders() == []


def test_inventory_skew_stops_cleanly_when_it_never_started():
    """With no instrument `on_start` stops before the timer exists, and
    `on_stop` cancelled that timer anyway, raising out of the stop."""
    from till_infinity.strategies.mm.inventory_skew import InventorySkew

    strategy = InventorySkew(_skew_config(instrument_id=InstrumentId.from_str("NOPE.BINANCE")))
    _run(strategy, _book(_wiggle(5)))
    assert strategy.is_stopped


_LOG_PROBE = """
import sys
sys.path.insert(0, sys.argv[1])
import test_rules_mm as t
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.enums import AccountType, BookType, OmsType
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.objects import Money
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from till_infinity.strategies.mm.inventory_skew import InventorySkew

engine = BacktestEngine(BacktestEngineConfig(
    trader_id="TEST-001", logging=LoggingConfig(log_level="INFO", log_colors=False)))
engine.add_venue(venue=Venue("BINANCE"), oms_type=OmsType.NETTING,
    account_type=AccountType.MARGIN, base_currency=None,
    starting_balances=[Money(10_000_000, USDT)], book_type=BookType.L2_MBP)
engine.add_instrument(TestInstrumentProvider.btcusdt_perp_binance())
engine.add_data(t._book(t._wiggle(200)))
engine.add_strategy(InventorySkew(t._skew_config(quote_interval_seconds=20)))
engine.run()
"""


def test_inventory_skew_logs_its_decisions_not_every_book_update():
    """It logged each book delta at info: on a live L2 feed, hundreds of lines a
    second burying the decisions. 200 updates and 10 refreshes here must log
    on the order of the refreshes, and must still log each decision - the
    control, so a silenced rule does not pass. A subprocess, because the
    framework's logger is configured once per process."""
    import pathlib
    import subprocess
    import sys

    tests = str(pathlib.Path(__file__).parent)
    out = subprocess.run(
        [sys.executable, "-c", _LOG_PROBE, tests],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    ).stdout
    own = [
        line
        for line in out.splitlines()
        if "InventorySkew" in line and "-->" not in line and "<--" not in line
    ]
    decisions = [line for line in own if "quote " in line]
    assert len(decisions) >= 9, f"expected a logged decision per refresh, got {len(decisions)}"
    assert len(own) < 40, f"{len(own)} lines of its own for 10 refreshes over 200 updates"


# ------------------------------------------------------------------ fee floor and stale book


def _every_rule(**fields):
    """Each rule's test config with `fields` replaced, `inventory_skew` and
    `level_aware` included. With no bars fed, `level_aware` quotes its plain pair."""
    from till_infinity.strategies.mm.inventory_skew import InventorySkew
    from till_infinity.strategies.mm.level_aware import LevelAware

    out = {
        name: (cls, type(cfg)(**{**cfg.dict(), **fields}))
        for name, (cls, cfg) in _configs().items()
    }
    skew = _skew_config()
    out["inventory_skew"] = (InventorySkew, type(skew)(**{**skew.dict(), **fields}))
    out["level_aware"] = (LevelAware, _level_config(**fields))
    return out


EVERY = sorted([*RULES, "inventory_skew", "level_aware"])


def _last_pair(engine):
    orders = engine.cache.orders()
    bid = next(float(o.price) for o in reversed(orders) if o.side == OrderSide.BUY)
    ask = next(float(o.price) for o in reversed(orders) if o.side == OrderSide.SELL)
    return bid, ask


@pytest.mark.parametrize("rule", EVERY)
def test_no_rule_quotes_narrower_than_two_maker_fees(rule):
    """A pair narrower than both legs' maker fee loses on every completed round
    trip in a flat market. At a 0.2% maker fee every test config is below the
    floor, so each must quote at least 0.4% of the mid wide - widened, not
    withdrawn: both sides still quote."""
    cls, config = _every_rule(maker_fee=0.002)[rule]
    bid, ask = _last_pair(_run(cls(config), _book(_wiggle(40))))
    assert ask - bid >= 0.004 * (MID - 0.5) - 1e-6


@pytest.mark.parametrize("rule", EVERY)
def test_a_quote_already_wider_than_the_floor_is_unchanged(rule):
    """The control: a floor far below the rule's own spread moves nothing."""
    quotes = []
    for fee in (0.0, 1e-7):
        cls, config = _every_rule(maker_fee=fee)[rule]
        quotes.append(_last_pair(_run(cls(config), _book(_wiggle(40)))))
    assert quotes[0] == quotes[1]


def test_a_lone_quote_at_the_bound_is_held_half_the_floor_from_the_mid():
    """With one side withheld at the inventory bound there is no pair to widen,
    so the remaining quote keeps at least half the floor from the mid - here a
    model ask at the mid is pushed out, and a far one is left alone."""
    from till_infinity.strategies.mm._quoting import floored

    assert floored(Quote(None, MID), MID, 0.001).ask == pytest.approx(MID * 1.0005)
    assert floored(Quote(MID - 100.0, None), MID, 0.001).bid == pytest.approx(MID - 100.0)
    pair = floored(Quote(MID - 1.0, MID + 3.0), MID, 0.001)
    assert pair.ask - pair.bid == pytest.approx(MID * 0.001)
    assert (pair.ask + pair.bid) / 2 == pytest.approx(MID + 1.0)


def _clock_ticks(first: int, last: int):
    """Trade ticks far from any quote, so the clock runs on with no book."""
    from nautilus_trader.test_kit.providers import TestInstrumentProvider
    from nautilus_trader.test_kit.stubs.data import TestDataStubs

    inst = TestInstrumentProvider.btcusdt_perp_binance()
    return [
        TestDataStubs.trade_tick(
            inst,
            price=MID,
            size=0.001,
            aggressor_side=AggressorSide.NO_AGGRESSOR,
            trade_id=f"c{s}",
            ts_event=(T0 + s) * 1_000_000_000 + 2,
            ts_init=(T0 + s) * 1_000_000_000 + 2,
        )
        for s in range(first, last)
    ]


@pytest.mark.parametrize("rule", EVERY)
def test_a_stale_book_withdraws_the_quotes(rule):
    """The book stops at 20 s while the clock runs to 80 s. Quotes resting on
    a book nobody is updating are a break, so they must come out within one
    refresh of `stale_book_seconds`; with the book running to the end - the
    control - a quote is still working at 75 s."""
    cls, config = _every_rule(stale_book_seconds=10.0)[rule]
    stale = cls(config)
    engine = _run(stale, _book(_wiggle(20)) + _clock_ticks(20, 80))
    assert stale.counts["stale_book"] > 0
    end = (T0 + 35) * 1_000_000_000
    assert all(o.ts_last <= end for o in engine.cache.orders())

    cls, config = _every_rule(stale_book_seconds=10.0)[rule]
    live = cls(config)
    engine = _run(live, _book(_wiggle(80)))
    assert live.counts["stale_book"] == 0
    late = (T0 + 75) * 1_000_000_000
    assert any(o.ts_init <= late <= o.ts_last for o in engine.cache.orders())


# ------------------------------------------------------------------ lifted_shift


def _balanced(n: int):
    """Buyer and seller alternating at one size: no imbalance and no change."""
    return [(AggressorSide.BUYER if k % 2 else AggressorSide.SELLER, 1.0) for k in range(n)]


def _blocks(n: int):
    """One buy of 3 then three sells of 1: by volume as balanced as `_balanced`,
    so a mean imbalance cannot tell them apart; by distribution, a block
    buyer against small sellers."""
    pattern = [(AggressorSide.BUYER, 3.0)] + [(AggressorSide.SELLER, 1.0)] * 3
    return [pattern[k % 4] for k in range(n)]


def _feed(indicator, tape, scale: float = 1.0):
    for n, (side, size) in enumerate(tape):
        indicator.handle_trade_tick(_tick(side, size=size * scale, n=n))


def test_lifted_w2_is_zero_on_one_sample_and_positive_between_two():
    rng = np.random.default_rng(1)
    a, b = rng.normal(size=(60, 2)), rng.normal(loc=2.0, size=(60, 2))
    ref = np.vstack([a, b])
    phi = lifted_shift.features(ref[::5], lifted_shift.bandwidth(ref))
    assert lifted_shift.lifted_w2(a, a, phi) == pytest.approx(0.0, abs=1e-9)
    assert lifted_shift.lifted_w2(a, b, phi) > 0.3


def test_tape_shift_sees_a_distribution_trade_flow_cannot():
    """The reason `lifted_shift` is not `flow_guard`: two tapes with the same
    zero volume imbalance, one even and one a block buyer against small
    sellers. `TradeFlow` must read 0 on both; `TapeShift` must read 0 on the
    unchanged tape - the control - and clearly above it after the switch."""
    window = 40
    readings = {}
    for name, recent in {"even": _balanced(window), "blocks": _blocks(window)}.items():
        tape = _balanced(2 * window) + recent
        shift, flow = TapeShift(window, 16), TradeFlow(window)
        _feed(shift, tape)
        _feed(flow, tape)
        assert flow.value == pytest.approx(0.0), name
        readings[name] = shift.reading()
    assert readings["even"] == pytest.approx(0.0, abs=1e-9)
    assert readings["blocks"] > 0.1


def test_tape_shift_rises_with_the_share_of_the_window_that_changed():
    """Planted at 0, 1/2 and all of the recent window: the reading must rise
    with the dose, or it is reacting to something other than the change."""
    window = 40
    reads = []
    for changed in (0, window // 2, window):
        tape = _balanced(2 * window) + _balanced(window - changed) + _blocks(changed)
        shift = TapeShift(window, 16)
        _feed(shift, tape)
        reads.append(shift.reading())
    assert reads[0] < reads[1] < reads[2]


def test_tape_shift_reads_the_same_whatever_the_size_unit():
    """Sizes in contracts or in thousandths must give one reading: the
    feature is ln size and the bandwidth is the median distance, so a unit is
    a shift both cancel. A rule reading raw sizes would widen on a relisting."""
    window = 30
    tape = _balanced(2 * window) + _blocks(window)
    reads = []
    for scale in (1.0, 1000.0):
        shift = TapeShift(window, 12)
        _feed(shift, tape, scale)
        reads.append(shift.reading())
    assert reads[0] > 0.05
    assert reads[0] == pytest.approx(reads[1], rel=1e-6)


def test_tape_shift_stays_in_range_and_near_zero_without_a_change():
    """On a stationary random tape the reading is bias-corrected toward 0 and
    never leaves 0..1; the dose test above is the control that it can move."""
    rng = random.Random(11)
    shift = TapeShift(50, 16)
    for n in range(400):
        side = AggressorSide.BUYER if rng.random() < 0.5 else AggressorSide.SELLER
        shift.handle_trade_tick(_tick(side, size=rng.lognormvariate(0.0, 1.0), n=n))
        value = shift.reading()
        assert 0.0 <= value <= 1.0
    assert value < 0.05


def test_lifted_shift_half_spread_is_the_base_at_no_shift():
    config = _configs()["lifted_shift"][1]
    base = lifted_shift.half_spread(0.0, 5.0, 0.0, config)
    assert base == pytest.approx(config.min_half_spread)
    wide = lifted_shift.half_spread(0.0, 5.0, 1.0, config)
    assert wide == pytest.approx(base * (1.0 + config.shift_widening))


def test_lifted_shift_widens_both_sides_when_the_tape_changes_shape():
    """Through the class on a still book at the 10.0 floor: the even tape -
    the control - must quote at the floor, and the tape that turns to blocks
    at second 50 must quote wider by the same amount on both sides. Both
    tapes have zero volume imbalance, so `flow_guard` would not move."""
    config = _configs()["lifted_shift"][1]
    tapes = {
        "even": lambda s: _balanced(60)[s],
        "blocks": lambda s: _balanced(60)[s] if s < 50 else _blocks(10)[s - 50],
    }
    halves = {}
    for name, tape in tapes.items():
        strategy = LiftedShift(config)
        engine = _run(strategy, _book([MID] * 60, trades=tape))
        orders = engine.cache.orders()
        bid = next(float(o.price) for o in reversed(orders) if o.side == OrderSide.BUY)
        ask = next(float(o.price) for o in reversed(orders) if o.side == OrderSide.SELL)
        halves[name] = (MID - bid, ask - MID)
    floor = MID * config.min_half_spread
    assert halves["even"][0] == pytest.approx(floor, abs=TICK)
    assert halves["even"][1] == pytest.approx(floor, abs=TICK)
    below, above = halves["blocks"]
    assert below > floor + 1.0
    assert above == pytest.approx(below, abs=TICK)


# ------------------------------------------------------------------ grid_mm


def _grid_config(**fields):
    from till_infinity.strategies.mm.grid_mm import GridMmConfig

    base = {
        "instrument_id": InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        "trade_size": SIZE,
        "max_inventory": BOUND,
        "num_levels": 3,
        "vol_window": 5,
        "close_positions_on_stop": False,
    }
    return GridMmConfig(**{**base, **fields})


def _grid(config):
    from till_infinity.strategies.mm.grid_mm import GridMm

    return GridMm(config)


def _resting(engine, second: int):
    """Orders working at `second`; `on_stop` closes everything, so the end is not it."""
    at = (T0 + second) * 1_000_000_000
    return [o for o in engine.cache.orders() if o.ts_init <= at < o.ts_last]


def _sides(orders):
    buys = sorted(float(o.price) for o in orders if o.side == OrderSide.BUY)
    sells = sorted(float(o.price) for o in orders if o.side == OrderSide.SELL)
    return buys, sells


def test_grid_rungs_are_the_tutorials_geometric_ladder():
    """With the first rung at the step, rung n is `mid (1 -/+ step)^n`: the
    tutorial's own example, 3 levels at 1% around 1000."""
    from till_infinity.strategies.mm.grid_mm import rungs

    ladder = rungs(1000.0, 0.01, 0.01, 3)
    assert [q.bid for q in ladder] == pytest.approx([990.0, 980.1, 970.299])
    assert [q.ask for q in ladder] == pytest.approx([1010.0, 1020.1, 1030.301])


def test_grid_step_scales_with_volatility_above_its_floor():
    """At zero or unknown variance the floor binds - the control - and a
    variance of 1e-6 a second over 60 s must widen the step to sqrt(6e-5)."""
    from till_infinity.strategies.mm.grid_mm import step

    config = _grid_config(min_step=0.001)
    assert step(None, config) == pytest.approx(0.001)
    assert step(0.0, config) == pytest.approx(0.001)
    assert step(1e-6, config) == pytest.approx(math.sqrt(6e-5))


def test_grid_rests_every_level_on_both_sides_and_never_crosses():
    """On a still book the grid must rest three bids below the ask touch and
    three asks above the bid touch, all distinct, nothing rejected or filled."""
    engine = _run(_grid(_grid_config()), _book(_wiggle(30)))
    orders = engine.cache.orders()
    buys, sells = _sides(_resting(engine, 28))
    assert len(set(buys)) == 3
    assert len(set(sells)) == 3
    assert max(buys) < MID - 0.5
    assert min(sells) > MID + 0.5
    assert not [o for o in orders if o.status == OrderStatus.REJECTED]
    assert not [o for o in orders if o.filled_qty > 0]


@pytest.mark.parametrize(("jump", "requotes"), [(0.0002, 1), (0.002, 2)], ids=["below", "past"])
def test_grid_recentres_only_when_the_mid_moves_past_the_threshold(jump, requotes):
    """At a 0.05% threshold a 0.02% step in the mid must leave the grid alone -
    the control - and a 0.2% step must replace it once, around the new mid. The rungs are
    set 0.02% out, so two of them fall inside the threshold and it is the one that binds."""
    config = _grid_config(requote_threshold=0.0005, min_step=0.0002, fee_margin=0.0)
    strategy = _grid(config)
    mids = [MID] * 20 + [MID * (1 + jump)] * 20
    engine = _run(strategy, _book(mids))
    assert strategy.counts["requoted"] == requotes
    buys, sells = _sides(_resting(engine, 38))
    centre = (max(buys) + min(sells)) / 2
    expected = MID * (1 + jump) if requotes == 2 else MID
    assert centre == pytest.approx(expected, abs=1.0)


@pytest.mark.parametrize("direction", [-1, 1], ids=["falling", "rising"])
def test_grid_bound_stops_the_loaded_side_and_the_other_keeps_quoting(direction):
    """A falling market sweeps the bids. Position plus working bids must never
    pass `max_inventory`, the fills must reach it - the control that the bound
    was exercised - and the ask side must still be quoted after it binds. The loss limit is
    off: it would close the loaded position, and it has its own tests."""
    strategy = _grid(_grid_config(step_vol_multiplier=0.0, loss_limit_fraction=None))
    engine = _run(strategy, _book(_trend(direction)))
    loaded = OrderSide.BUY if direction < 0 else OrderSide.SELL
    fills = sorted((o for o in engine.cache.orders() if o.filled_qty > 0), key=lambda o: o.ts_last)
    running, peak, full_at = Decimal(0), Decimal(0), None
    for order in fills:
        running += order.filled_qty.as_decimal() * (1 if order.side == OrderSide.BUY else -1)
        peak = max(peak, abs(running))
        if full_at is None and abs(running) == BOUND:
            full_at = order.ts_last
    assert peak <= BOUND
    assert full_at is not None, "fills never reached the bound, so it was not exercised"
    assert all(o.side == loaded for o in fills)
    key = "bid_at_limit" if loaded == OrderSide.BUY else "ask_at_limit"
    assert strategy.counts[key] > 0
    other = [o for o in engine.cache.orders() if o.side != loaded and o.ts_init > full_at]
    assert other, "the unloaded side stopped quoting when the loaded side hit the bound"


@pytest.mark.parametrize(("fee", "wide"), [(0.0, False), (0.002, True)], ids=["no_fee", "fee"])
def test_grid_fee_floor_moves_rungs_set_too_tight_outward(fee, wide):
    """A 0.001% step pairs the inner rungs about 1.0 apart. At a 0.2% maker fee
    the inner pair must sit at least 0.4% of the mid apart and every level must
    still rest, spaced outward; at no fee - the control - the pair stays tight."""
    config = _grid_config(min_step=0.00001, maker_fee=fee, fee_margin=0.0)
    engine = _run(_grid(config), _book([MID] * 20))
    buys, sells = _sides(_resting(engine, 18))
    assert len(set(buys)) == 3
    assert len(set(sells)) == 3
    inner = min(sells) - max(buys)
    if wide:
        assert inner >= 0.004 * MID - 1e-6
    else:
        assert inner < 2.0


def test_grid_stale_book_withdraws_every_rung():
    """The book stops at 20 s while the clock runs on: every rung must come out.
    With the book running to the end - the control - rungs still rest at 75 s."""
    config = _grid_config(stale_book_seconds=10.0)
    stale = _grid(config)
    engine = _run(stale, _book(_wiggle(20)) + _clock_ticks(20, 80))
    assert stale.counts["stale_book"] > 0
    end = (T0 + 35) * 1_000_000_000
    assert all(o.ts_last <= end for o in engine.cache.orders())

    live = _grid(config)
    engine = _run(live, _book(_wiggle(80)))
    assert live.counts["stale_book"] == 0
    late = (T0 + 75) * 1_000_000_000
    assert any(o.ts_init <= late <= o.ts_last for o in engine.cache.orders())


def _spot_grid_run(strategy, mids, usdt=1_000_000.0, btc=10):
    """`strategy` on BTCUSDT spot, a CASH account holding `btc` this rule never bought."""
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import BTC, USDT
    from nautilus_trader.model.enums import AccountType, BookType, OmsType
    from nautilus_trader.model.objects import Money
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    inst = TestInstrumentProvider.btcusdt_binance()
    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(log_level="ERROR"))
    )
    balances = [Money(usdt, USDT)] + ([Money(btc, BTC)] if btc else [])
    engine.add_venue(
        venue=inst.id.venue,
        oms_type=OmsType.NETTING,
        account_type=AccountType.CASH,
        base_currency=None,
        starting_balances=balances,
        book_type=BookType.L2_MBP,
    )
    engine.add_instrument(inst)
    engine.add_data(_book(mids, inst=inst))
    engine.add_strategy(strategy)
    engine.run()
    return engine


def _spot_grid(**fields):
    return _grid(
        _grid_config(
            instrument_id=InstrumentId.from_str("BTCUSDT.BINANCE"),
            step_vol_multiplier=0.0,
            max_inventory=Decimal("1"),
            **fields,
        )
    )


def _down_then_up() -> list[float]:
    """Still, then three 1% falls that fill bids, then six 1% rises that fill asks."""
    mids = _wiggle(20)
    for s in range(36):
        direction = -1 if s < 12 else 1
        mids.append(mids[-1] * (1 + direction * 0.01) if s % 4 == 0 else mids[-1])
    return mids


def _both_at(engine, second: int):
    """Bids and asks resting at `second`."""
    return _sides(_resting(engine, second))


def _stock_orders(engine):
    """The stock and rebalance orders, at market or resting: tagged, where the quotes are not."""
    return [o for o in engine.cache.orders() if any(t.startswith("MM_") for t in o.tags or [])]


@pytest.mark.parametrize("usdt", [1_000_000.0, 1_000.0], ids=["funded", "too_small"])
def test_grid_on_spot_buys_its_stock_then_rests_both_sides_together(usdt):
    """Spot cannot short, so the asks' coin is bought at the first quote: then three bids and
    three asks rest together. 2% of 1,000 USDT over six quotes is under the 10 USDT minimum,
    so the control quotes neither side and buys nothing - never one side alone."""
    strategy = _spot_grid()
    engine = _spot_grid_run(strategy, _wiggle(30), usdt=usdt, btc=0)
    buys, sells = _both_at(engine, 28)
    if usdt > 1_000.0:
        assert len(_stock_orders(engine)) == 1
        assert (len(set(buys)), len(set(sells))) == (3, 3)
    else:
        assert engine.cache.orders() == []
        assert strategy.stock.size is None


def test_grid_on_spot_never_sells_coin_the_wallet_held_before_it():
    """The account holds 10 BTC no desk bought. Through a fall and a rise that fill both sides
    and rebalance, this desk sells only what it bought, so the 10 stay."""
    from nautilus_trader.model.currencies import BTC
    from nautilus_trader.model.identifiers import Venue

    strategy = _spot_grid()
    engine = _spot_grid_run(strategy, _down_then_up(), btc=10)
    filled = [o for o in engine.cache.orders() if o.filled_qty > 0]
    bought = sum(o.filled_qty.as_decimal() for o in filled if o.side == OrderSide.BUY)
    sold = sum(o.filled_qty.as_decimal() for o in filled if o.side == OrderSide.SELL)
    assert sold > 0, "no ask filled, so the sell side was not exercised"
    assert sold <= bought
    held = engine.portfolio.account(Venue("BINANCE")).balance_total(BTC).as_decimal()
    assert held >= Decimal(10)


@pytest.mark.parametrize(
    ("direction", "key"), [(-1, "rebalance_sell"), (1, "rebalance_buy")], ids=["fall", "rise"]
)
def test_grid_on_spot_rebalances_a_swept_side_and_quotes_both_again(direction, key):
    """A sweep that fills every rung on one side leaves nothing to rest there. The stock is
    reset - here at market, as each 1% step passes the drift bound - and both sides rest
    again; the long never passes six rungs. The fall guard is off: a 12% fall holds the bids
    off, which `test_rules_mm_guard.py` tests."""
    strategy = _spot_grid(guard_drop=None)
    engine = _spot_grid_run(strategy, _trend(direction) + [_trend(direction)[-1]] * 20, btc=0)
    assert strategy.stock.counts[key] > 0, "the side was never exhausted"
    buys, sells = _both_at(engine, len(_trend(direction)) + 18)
    assert buys
    assert sells
    running, peak = Decimal(0), Decimal(0)
    for o in sorted(
        (o for o in engine.cache.orders() if o.filled_qty > 0), key=lambda o: o.ts_last
    ):
        running += o.filled_qty.as_decimal() * (1 if o.side == OrderSide.BUY else -1)
        peak = max(peak, running)
    assert running >= 0
    assert peak <= 6 * strategy.stock.size


@pytest.mark.parametrize(
    ("cash", "trade_size", "expected"),
    [(15_000.0, "0.5", "0.00999"), (1_000_000.0, "0.010", "0.010"), (100.0, "0.5", None)],
    ids=["cash_binds", "trade_size_binds", "under_minimum"],
)
def test_spot_quote_size_is_a_share_of_the_free_cash_over_the_quotes(cash, trade_size, expected):
    """A tenth of 15,000 USDT over 3 quotes at 50,000 plus the 0.1% fee is 0.009990 BTC; an
    ample balance leaves `trade_size` alone - the control - and 100 USDT buys under the
    10 USDT minimum notional, which is no quote rather than a rejected order."""
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    from till_infinity.strategies.mm._quoting import spot_rung

    inst = TestInstrumentProvider.btcusdt_binance()
    got = spot_rung(inst, Decimal(trade_size), 3, cash, MID, 0.10)
    assert got == (None if expected is None else Decimal(expected))


def test_the_mm_share_is_two_percent_unless_set(monkeypatch):
    """The operator's budget, separate from the NFI entry share; a bad value is the default."""
    from till_infinity.strategies.mm._quoting import mm_share

    monkeypatch.delenv("TRADING_MM_SPOT_SHARE", raising=False)
    monkeypatch.setenv("TRADING_SPOT_MAX_ENTRY_SHARE", "0.5")
    assert mm_share() == 0.02
    monkeypatch.setenv("TRADING_MM_SPOT_SHARE", "0.05")
    assert mm_share() == 0.05
    monkeypatch.setenv("TRADING_MM_SPOT_SHARE", "7")
    assert mm_share() == 0.02


def test_a_leaving_desk_cancels_first_and_sells_only_once_nothing_rests():
    """Leaving the universe: resting quotes lock coin, so they are cancelled before any sell;
    with none left - the control - the holding is sold."""
    from types import SimpleNamespace

    from till_infinity.strategies.mm import _quoting

    done: list[str] = []
    strategy = SimpleNamespace(cancel_all_orders=lambda iid: done.append("cancel"))
    stock = _quoting.SpotStock(strategy, SimpleNamespace(id="X"), 1)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_quoting, "close_all", lambda s, iid: done.append("sell"))
        patch.setattr(stock, "_working", lambda: ["order"])
        stock.leave()
        patch.setattr(stock, "_working", list)
        stock.leave()
    assert done == ["cancel", "sell"]


@pytest.mark.parametrize("rule", RULES)
@pytest.mark.parametrize("usdt", [1_000_000.0, 300.0], ids=["funded", "too_small"])
def test_each_rule_on_spot_rests_a_bid_and_an_ask_together(rule, usdt):
    """Every one-order-a-side rule on spot, from an empty wallet: the stock is bought before
    any quote, then a bid and an ask rest at once. Unsizable - the control - quotes neither."""
    cls, config = _configs("BTCUSDT.BINANCE")[rule]
    strategy = cls(config)
    engine = _spot_grid_run(strategy, _wiggle(30), usdt=usdt, btc=0)
    buys, sells = _both_at(engine, 28)
    if usdt > 300.0:
        stock = min(_stock_orders(engine), key=lambda o: o.ts_init)
        limits = [o for o in engine.cache.orders() if o.order_type == OrderType.LIMIT]
        assert stock.ts_init < min(o.ts_init for o in limits), "quoted before the stock"
        assert (len(buys), len(sells)) == (1, 1)
        assert not [o for o in engine.cache.orders() if o.status == OrderStatus.REJECTED]
    else:
        assert engine.cache.orders() == []


def test_a_rule_that_drops_one_side_on_spot_quotes_neither():
    """Never one-sided on spot: `microprice` with its ask taken away sends no limit order at
    all. `test_each_rule_on_spot_rests_a_bid_and_an_ask_together` is the control."""
    cls, config = _configs("BTCUSDT.BINANCE")["microprice"]

    class BidOnly(cls):
        def on_start(self):
            super().on_start()
            place = self._quoter.place
            self._quoter.place = lambda quote, size=None: place(Quote(quote.bid, None), size)

    engine = _spot_grid_run(BidOnly(config), _wiggle(30), btc=0)
    assert not [o for o in engine.cache.orders() if o.order_type == OrderType.LIMIT]


def _swept(direction: int) -> list[float]:
    """Still, then four 0.2% steps that fill every rung on one side, then still again: a
    wiggle 1.0 wide around the new level, so an order resting at the touch can be filled."""
    mids = _wiggle(20)
    for s in range(8):
        mids.append(mids[-1] * (1 + direction * 0.002) if s % 2 == 0 else mids[-1])
    return mids + [mids[-1] + m - MID for m in _wiggle(40)]


def _rebalances(engine):
    return [o for o in _stock_orders(engine) if "MM_STOCK" not in o.tags]


def _liquidity(order):
    return {e.liquidity_side for e in order.events if isinstance(e, OrderFilled)}


@pytest.mark.parametrize(
    ("direction", "side"), [(-1, OrderSide.SELL), (1, OrderSide.BUY)], ids=["trim", "restock"]
)
def test_a_spot_grid_trims_and_restocks_with_a_maker_order_at_the_touch(direction, side):
    """At market each rebalance paid the spread and the taker fee, which in production cost
    more than the quotes earned. A dip that fills every bid is trimmed, and a rise that fills
    every ask restocked, by one post-only order at the near touch, filled as a maker. With
    `rebalance_wait_seconds=None` - the control - the same sweep goes at market."""
    for wait in (120.0, None):
        strategy = _spot_grid(rebalance_wait_seconds=wait)
        engine = _spot_grid_run(strategy, _swept(direction), btc=0)
        rebalances = _rebalances(engine)
        assert rebalances, "no side was swept, so there was nothing to rebalance"
        assert {o.side for o in rebalances} == {side}
        assert all(o.filled_qty > 0 for o in rebalances)
        if wait is None:
            assert {o.order_type for o in rebalances} == {OrderType.MARKET}
            continue
        assert {o.order_type for o in rebalances} == {OrderType.LIMIT}
        assert all(o.is_post_only for o in rebalances)
        assert set().union(*map(_liquidity, rebalances)) == {LiquiditySide.MAKER}
        buys, sells = _both_at(engine, len(_swept(direction)) - 2)
        assert buys, "the bids rest again once the rebalance has filled"
        assert sells, "the asks rest again once the rebalance has filled"


@pytest.mark.parametrize(
    ("fields", "to_market"),
    [
        ({"rebalance_max_drift": 0.005}, True),
        ({"rebalance_wait_seconds": 3.0, "rebalance_max_drift": 1.0}, True),
        ({"rebalance_wait_seconds": 1e6, "rebalance_max_drift": 1.0}, False),
    ],
    ids=["drift", "timeout", "neither"],
)
def test_a_resting_rebalance_goes_at_market_past_its_drift_or_its_wait(fields, to_market):
    """While the rebalance rests no quote does, so a market that runs from it must not hold
    the desk one-sided. A 1% step passes a 0.5% drift bound and three seconds pass a 3 s
    wait: the resting order is cancelled and sent at market. With both out of reach - the
    control - it follows the touch instead and never goes at market."""
    strategy = _spot_grid(**fields)
    engine = _spot_grid_run(strategy, _trend(-1), btc=0)
    rebalances = _rebalances(engine)
    first = min(rebalances, key=lambda o: o.ts_init)
    assert first.order_type == OrderType.LIMIT
    market = [o for o in rebalances if o.order_type == OrderType.MARKET]
    assert bool(market) == to_market
    assert (strategy.stock.counts["to_market"] > 0) == to_market
    if to_market:
        assert first.status == OrderStatus.CANCELED
        assert first.ts_last <= market[0].ts_init
    else:
        assert strategy.stock.counts["repegged"] > 0, "the touch never moved from the order"


@pytest.mark.parametrize(("ahead", "refused"), [(0.22, 3), (0.0, 0)], ids=["ahead", "level"])
def test_a_refused_post_only_stock_order_steps_a_tick_out_and_never_goes_at_market(ahead, refused):
    """On demo the venue matches on its own book while the node prices from another feed, a
    tick or two apart, and a post-only order at the feed's touch is refused for taking. Fed
    a bid 0.02 over the venue's ask, the stock buy is refused three times, one 0.01 tick
    further out each time, then rests - never at market. A feed that agrees - the control -
    is refused nothing."""
    from till_infinity.strategies.mm.grid_mm import GridMm

    class Ahead(GridMm):
        def _stocked(self, at):
            return super()._stocked(Top(at.bid + ahead, at.ask + ahead, 1.0, 1.0))

    config = _spot_grid(rebalance_wait_seconds=1e6).config
    strategy = Ahead(config)
    engine = _spot_grid_run(strategy, [MID] * 30, btc=0)
    stock = sorted(_stock_orders(engine), key=lambda o: o.ts_init)
    assert strategy.stock.counts["post_only_refused"] == refused
    assert [o.status == OrderStatus.REJECTED for o in stock] == [True] * refused + [False]
    ask = MID + 0.1
    assert [float(o.price) for o in stock] == pytest.approx(
        [ask + ahead - 0.2 - 0.01 * n for n in range(refused + 1)]
    )
    assert all(o.order_type == OrderType.LIMIT for o in stock)


@pytest.mark.parametrize(("post_only", "refused"), [(True, True), (False, False)])
def test_a_refusal_bybit_spot_reports_as_unknown_still_reads_as_a_post_only_refusal(
    post_only, refused
):
    """On Bybit spot demo a post-only order that would take never comes back
    `due_post_only`: the venue keeps no record of it, and reconciliation rejects it
    `UNKNOWN` - 100 of 100 rejections over the demo runs. Read as a failure it waited 60 s
    and spent the rebalance's wait. A plain limit rejected the same way - the control - is
    not a post-only refusal."""
    from nautilus_trader.model.events import OrderRejected
    from nautilus_trader.model.identifiers import AccountId
    from nautilus_trader.test_kit.providers import TestInstrumentProvider
    from nautilus_trader.test_kit.stubs.events import TestEventStubs
    from nautilus_trader.test_kit.stubs.execution import TestExecStubs

    from till_infinity.strategies.mm._quoting import refused_post_only

    order = TestExecStubs.limit_order(
        instrument=TestInstrumentProvider.btcusdt_binance(), post_only=post_only
    )
    order.apply(TestEventStubs.order_submitted(order))
    event = OrderRejected(
        order.trader_id,
        order.strategy_id,
        order.instrument_id,
        order.client_order_id,
        AccountId("BYBIT-UNIFIED"),
        "UNKNOWN",
        UUID4(),
        0,
        0,
        False,
        False,
    )
    order.apply(event)
    assert order.status == OrderStatus.REJECTED
    assert refused_post_only(order) is refused


def test_grid_waits_for_the_mid_to_pass_two_inner_rungs_before_recentring():
    """On spot the inner rung is 0.2% out. A 0.3% step - past one rung, inside two - must
    leave the grid where it is; 0.5% - the control - must move it. The stock goes at market:
    nothing trades to a bid resting on a flat book."""
    for jump, requotes in ((0.003, 1), (0.005, 2)):
        strategy = _spot_grid(rebalance_wait_seconds=None)
        mids = [MID] * 20 + [MID * (1 + jump)] * 20
        _spot_grid_run(strategy, mids, btc=0)
        assert strategy.counts["requoted"] == requotes, jump


def _inner_and_spacing(strategy, engine, second: int) -> tuple[float, float, float]:
    """The inner bid's and ask's distance from the mid the grid was set at, and the
    narrowest gap between neighbouring rungs, each a fraction of that mid."""
    buys, sells = _both_at(engine, second)
    assert (len(buys), len(sells)) == (3, 3)
    mid = strategy.anchor
    gaps = [b / a - 1.0 for a, b in itertools.pairwise(buys)]
    gaps += [b / a - 1.0 for a, b in itertools.pairwise(sells)]
    return 1.0 - max(buys) / mid, min(sells) / mid - 1.0, min(gaps)


@pytest.mark.parametrize(
    "fields", [{}, {"min_step": 0.001, "fee_margin": 0.0}], ids=["default", "old"]
)
def test_a_spot_grid_rests_its_inner_rungs_twenty_bps_from_the_mid(fields):
    """At Bybit spot's 0.1% maker fee an inner rung 10 bps out earns its fee and nothing:
    on prod 418 fills lost 145 USDT, 100 of it fees. Rounded to the tick, the inner bid and
    ask rest at least 0.2% from the mid and the rungs 0.2% apart. The old 0.1% defaults -
    the control - rest at 0.1%, so the assertion can tell the two apart."""
    strategy = _spot_grid(**fields)
    engine = _spot_grid_run(strategy, _wiggle(30), btc=0)
    bid, ask, gap = _inner_and_spacing(strategy, engine, 28)
    if fields:
        assert bid < 0.0011
        assert ask < 0.0011
        return
    assert bid >= 0.002 - 1e-12
    assert ask >= 0.002 - 1e-12
    assert bid < 0.0021, "the bid is set further out than the 20 bps asked for"
    assert gap >= 0.002 - 1e-12


@pytest.mark.parametrize(
    ("fields", "inner"), [({}, 0.003), ({"fee_margin": 0.0}, 0.002)], ids=["default", "none"]
)
def test_a_spot_grid_on_a_dearer_coin_holds_its_inner_rung_past_the_fee(fields, inner):
    """A coin charging 0.2% a side would earn nothing at a fixed 20 bps. The default margin
    holds each inner rung 10 bps past its own fee, 0.3% out; with no margin - the control -
    the step's 0.2% floor sets it."""
    strategy = _spot_grid(maker_fee=0.002, **fields)
    engine = _spot_grid_run(strategy, _wiggle(30), btc=0)
    bid, ask, _ = _inner_and_spacing(strategy, engine, 28)
    assert bid == pytest.approx(inner, abs=1e-5)
    assert ask == pytest.approx(inner, abs=1e-5)


@pytest.mark.parametrize("mid", [2.0, 2.0004, 2.0013, 7.3337, 0.051235])
def test_rounding_to_the_tick_never_brings_an_inner_rung_inside_twenty_bps(mid):
    """A tick of 5 bps - the scan's largest - rounds each rung away from the mid, never
    toward it: through `step`, `rungs` and `on_grid` at the defaults and Bybit spot's fee,
    the inner bid and ask stay at least 0.2% out on a book 10 bps wide."""
    from till_infinity.strategies.mm._quoting import fee_spread, on_grid
    from till_infinity.strategies.mm.grid_mm import rungs, step

    config = _grid_config()
    tick = 10 ** math.floor(math.log10(mid * 0.0005))
    at = Top(mid * 0.9995, mid * 1.0005, 1.0, 1.0)
    floor = fee_spread(0.001, config.fee_margin)
    spacing = step(None, config)
    inner = max(spacing, floor / 2.0)
    placed = on_grid(rungs(at.mid, inner, spacing, 3)[0], tick, at, floor)
    assert 1.0 - placed.bid / at.mid >= 0.002 - 1e-12
    assert placed.ask / at.mid - 1.0 >= 0.002 - 1e-12


# ------------------------------------------------------------------ level_aware


def test_level_proximity_is_one_at_the_level_and_falls_by_e_per_decay():
    """The level term is a distance, never a gate: 1 at the level, e^-1 at
    `decay_widths` widths, and exactly 0 - the control - with no live level."""
    from till_infinity.strategies.mm.level_aware import proximity

    assert proximity(MID, MID, 10.0, 2.0) == pytest.approx(1.0)
    assert proximity(MID - 20.0, MID, 10.0, 2.0) == pytest.approx(math.exp(-1.0))
    assert proximity(MID - 200.0, MID, 10.0, 2.0) < 1e-4
    assert proximity(None, MID, 10.0, 2.0) == 0.0


def test_level_width_is_the_mean_absolute_increment_in_price_units():
    """Equation (1) of the paper over a rolling window: steps of 10.0 and 30.0
    alternating at BTC scale read 20.0 - price units, which the proximity
    divides a price distance by - and None until the window is full."""
    from till_infinity.strategies.mm.level_aware import Width

    width = Width(window=4)
    closes = [MID, MID + 10, MID - 20, MID - 10, MID - 40]
    for close in closes[:-1]:
        width.update(close)
    assert width.value is None
    width.update(closes[-1])
    assert width.value == pytest.approx(20.0)


def _level_quotes(support=0.0, resistance=0.0, held=0.0, lean=0.0):
    from till_infinity.strategies.mm import level_aware

    return level_aware.quotes(
        MID,
        0.0005,
        held,
        support,
        resistance,
        widening=1.0,
        lean=lean,
        inventory_skew=0.5,
    )


def test_with_no_level_near_the_quotes_are_the_plain_symmetric_ones():
    bid, ask = _level_quotes()
    assert MID - bid == pytest.approx(MID * 0.0005)
    assert ask - MID == pytest.approx(MID * 0.0005)


@pytest.mark.parametrize(("support", "resistance"), [(1.0, 0.0), (0.0, 1.0), (0.6, 0.2)])
def test_near_a_level_both_sides_widen_and_stay_centred_without_a_lean(support, resistance):
    """The default level term is symmetric: a break and a bounce are both
    large moves, so both sides widen by the nearer level's proximity, and
    with `bounce_lean` 0 the centre does not move."""
    bid, ask = _level_quotes(support, resistance)
    near = max(support, resistance)
    assert ask - MID == pytest.approx(MID * 0.0005 * (1 + near))
    assert MID - bid == pytest.approx(ask - MID)


@pytest.mark.parametrize(("support", "resistance", "up"), [(1.0, 0.0, True), (0.0, 1.0, False)])
def test_the_bounce_lean_targets_inventory_on_the_bounce_side(support, resistance, up):
    """With a lean, flat inventory near support is short of a long target, so
    the centre rises toward buying; near resistance it falls. Holding exactly
    the target cancels the lean - the control that it is a target, not a push."""
    bid, ask = _level_quotes(support, resistance, lean=0.5)
    centre = (bid + ask) / 2
    assert (centre > MID) is up
    target = 0.5 * (support - resistance)
    bid, ask = _level_quotes(support, resistance, held=target, lean=0.5)
    assert (bid + ask) / 2 == pytest.approx(MID)


def _bars(closes):
    from nautilus_trader.model.data import Bar, BarType
    from nautilus_trader.model.objects import Price, Quantity

    bar_type = BarType.from_str("BTCUSDT-PERP.BINANCE-1-SECOND-LAST-EXTERNAL")
    out = []
    for s, close in enumerate(closes):
        ts = (T0 + s) * 1_000_000_000 + 500_000_000
        out.append(
            Bar(
                bar_type,
                Price(close + 1.0, 1),
                Price(close + 2.0, 1),
                Price(close - 2.0, 1),
                Price(close, 1),
                Quantity(1.0, 3),
                ts,
                ts,
            )
        )
    return bar_type, out


def _level_config(bar_type=None, **fields):
    from nautilus_trader.model.data import BarType

    from till_infinity.strategies.mm.level_aware import LevelAwareConfig

    return LevelAwareConfig(
        instrument_id=InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        bar_type=bar_type or BarType.from_str("BTCUSDT-PERP.BINANCE-1-SECOND-LAST-EXTERNAL"),
        trade_size=SIZE,
        max_inventory=BOUND,
        swing_reach=3,
        width_window=10,
        quote_interval_seconds=2,
        close_positions_on_stop=False,
        **fields,
    )


def _level_run(book_mid: float, **fields):
    """A V in the bars - down 10.0 a bar to a swing low at 50,000, then up -
    and a book held at `book_mid`, independent of the bars."""
    from till_infinity.strategies.mm.level_aware import LevelAware

    closes = [MID + 100.0 - 10.0 * s for s in range(11)] + [MID + 10.0 * s for s in range(1, 30)]
    bar_type, bars = _bars(closes)
    strategy = LevelAware(_level_config(bar_type, **fields))
    engine = _run(strategy, _book([book_mid] * 40) + bars)
    orders = engine.cache.orders()
    bid = next(float(o.price) for o in reversed(orders) if o.side == OrderSide.BUY)
    ask = next(float(o.price) for o in reversed(orders) if o.side == OrderSide.SELL)
    return strategy, bid, ask


def test_level_aware_widens_near_the_swing_low_against_a_book_far_from_it():
    """Through the class, with the swing confirmed by `facts.structure.Fold`
    on registered bars: a book 5.0 above the swing low (half a width) must
    quote wider than the same rule with the book 500.0 above it - the
    control, where no level is near and the quotes are the plain ones."""
    near, near_bid, near_ask = _level_run(MID + 5.0)
    far, far_bid, far_ask = _level_run(MID + 500.0)
    assert near.fold.low == pytest.approx(MID - 2.0)
    assert near.fold.low_live
    assert near.width.value == pytest.approx(10.0)
    assert far_ask - far_bid == pytest.approx(2 * (MID + 500.0) * 0.0005, abs=2 * TICK)
    assert (near_ask - near_bid) > 1.5 * (far_ask - far_bid)
    assert near.counts["near_level"] > 0
    assert far.counts["near_level"] == 0


def test_level_aware_leans_up_near_support_only_when_told_to():
    """`bounce_lean` 0.5 near the swing low lifts the quotes' centre above the
    mid; the default 0 - the control - keeps it on the mid."""
    _, bid, ask = _level_run(MID + 5.0, bounce_lean=0.5)
    _, plain_bid, plain_ask = _level_run(MID + 5.0)
    mid = MID + 5.0
    assert (plain_bid + plain_ask) / 2 == pytest.approx(mid, abs=TICK)
    assert (bid + ask) / 2 > mid + TICK


def _pinned_run(ahead: float = 0.0, **fields):
    """`_level_run`'s V with the book on the swing low, leaning 10 half-spreads toward the
    bounce, so the model's bid lands past the ask touch. The rule reads a feed `ahead` above
    the venue's book, as demo's mainnet feed reads against the demo account's own book."""
    from till_infinity.strategies.mm import level_aware

    real_top, real_quotes = level_aware.top, level_aware.quotes
    raw: list[float] = []

    def feed(book):
        at = real_top(book)
        return at and Top(at.bid + ahead, at.ask + ahead, at.bid_size, at.ask_size)

    def model(*args, **kwargs):
        pair = real_quotes(*args, **kwargs)
        raw.append(pair[0])
        return pair

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(level_aware, "top", feed)
        patch.setattr(level_aware, "quotes", model)
        strategy, *_ = _level_run(MID - 2.0, bounce_lean=1.0, inventory_skew=10.0, **fields)
    return strategy, raw


def _bids(strategy):
    orders = strategy.cache.orders(side=OrderSide.BUY)
    return sorted(orders, key=lambda o: o.ts_init)


def test_level_aware_never_bids_at_or_over_the_ask_whatever_the_level_wants():
    """At the swing low with a full bounce lean the model's bid lands past the ask touch.
    Every placed bid must still sit strictly under the ask touch and nothing be refused. The
    raw model bids are the control: they reached the touch, so the clamp had work to do."""
    strategy, raw = _pinned_run()
    ask_touch = MID - 2.0 + 0.1
    assert max(raw) >= ask_touch, "the model never reached the touch; the test is vacuous"
    bids = _bids(strategy)
    assert bids
    assert all(float(o.price) < ask_touch for o in bids)
    asks = strategy.cache.orders(side=OrderSide.SELL)
    assert asks
    assert all(float(o.price) > ask_touch - 0.2 for o in asks)
    assert not [o for o in strategy.cache.orders() if o.status == OrderStatus.REJECTED]


@pytest.mark.parametrize(
    ("ahead", "first"),
    [(0.22, [0.1, 0.0, -0.1]), (1.0, [0.9, 0.8, 0.7, 0.6]), (0.0, [-0.1])],
    ids=["two_ticks", "past_the_bound", "agrees"],
)
def test_a_refused_level_aware_quote_steps_a_tick_out_and_goes_again(ahead, first):
    """A bid the venue refuses for taking goes again at once a tick lower, up to three
    ticks, as a post-only limit - never at market. A feed 0.22 ahead rests on the third
    try; one 1.0 ahead stops three ticks out and each later quote is refused once, not
    four times. A feed that agrees - the control - is refused nothing."""
    from till_infinity.strategies.mm._quoting import MAX_STEPS

    strategy, _ = _pinned_run(ahead)
    ask_touch = MID - 2.0 + 0.1
    pinned = [o for o in _bids(strategy) if float(o.price) > ask_touch - 1.0]
    rejected = [o.status == OrderStatus.REJECTED for o in pinned]
    far = ahead >= 1.0
    assert [float(o.price) - ask_touch for o in pinned[: len(first)]] == pytest.approx(first)
    assert rejected[: len(first)] == [True] * (len(first) - 1) + [far]
    assert strategy._quoter.out[OrderSide.BUY] == min(len(first) - 1, MAX_STEPS)
    assert all(o.order_type == OrderType.LIMIT and o.is_post_only for o in pinned)
    if far:
        later = pinned[len(first) :]
        assert later, "no later quote; the bound was never exercised"
        assert all(float(o.price) == pytest.approx(ask_touch + 0.6) for o in later)
    else:
        assert sum(rejected) == len(first) - 1


@pytest.mark.parametrize("hold", [0, None], ids=["none", "default"])
def test_a_step_out_holds_across_quotes_until_the_refusals_stop(hold):
    """A feed 0.22 ahead for the whole run: held, the two-tick step found at the first
    refusal serves every later quote. With no hold each 2 s quote starts at the model's
    price and is refused twice again; the default hold - the control - is refused twice."""
    from till_infinity.strategies.mm import _quoting

    with pytest.MonkeyPatch.context() as patch:
        if hold is not None:
            patch.setattr(_quoting, "STEP_HOLD_NS", hold)
        strategy, _ = _pinned_run(0.22)
    refused = strategy._quoter.refused[OrderSide.BUY]
    assert refused > 10 if hold == 0 else refused == 2


@pytest.mark.parametrize(
    ("instrument", "wanted", "sent"),
    [
        ("BIRBUSDT-SPOT.BYBIT", 10, 50),
        ("ETHUSDT-LINEAR.BYBIT", 600, 500),
        ("BIRBUSDT-SPOT.BYBIT", 1, 1),
        ("BTCUSDT.BINANCE", 10, 10),
    ],
    ids=["spot_10", "linear_past_max", "served_as_is", "other_venue"],
)
def test_a_book_is_asked_for_at_a_depth_the_venue_streams(instrument, wanted, sent):
    """Bybit spot streams 1, 50, 200 and 1000 levels: a depth-10 book is acknowledged and
    never sent, which left every scanned desk on demo with an empty book. Another venue's
    depth - the control - is passed through."""
    from nautilus_trader.model.identifiers import InstrumentId

    from till_infinity.strategies.mm._quoting import depth

    assert depth(InstrumentId.from_str(instrument), wanted) == sent


def test_a_spot_quote_is_sized_by_the_budget_not_the_rule_s_coin_size():
    """`trade_size` is in coin and the node passes 1 for every rule: one coin of a 0.10 token
    is 0.1 USDT, under every minimum. 2% of 1,000,000 USDT over six BTC quotes at 50,000 is
    0.0666, whatever `trade_size` says."""
    strategy = _spot_grid()
    _spot_grid_run(strategy, _wiggle(30), usdt=1_000_000.0, btc=0)
    assert Decimal("0.0665") < strategy.stock.size <= Decimal("0.0667")


def _limits(engine):
    return [o for o in engine.cache.orders() if o.order_type == OrderType.LIMIT]


def test_a_spot_grid_moves_its_rungs_rather_than_cancelling_them():
    """A cancel leaves its side empty until the venue confirms it, about 6 s on Bybit demo,
    and an ask's coin stays locked till then. A 0.5% step re-centres the grid, which on spot
    amends its six rungs: six limit orders in all, where cancel-and-replace sends twelve.
    The stock goes at market: nothing trades to a bid resting on a flat book."""
    strategy = _spot_grid(rebalance_wait_seconds=None)
    engine = _spot_grid_run(strategy, [MID] * 20 + [MID * 1.005] * 20, btc=0)
    assert strategy.counts["requoted"] == 2
    assert strategy.counts["amended"] > 0
    assert len(_limits(engine)) == 6


@pytest.mark.parametrize("rule", ["avellaneda_stoikov", "glft", "stacked"])
def test_a_spot_quoter_amends_its_quotes_rather_than_cancelling_them(rule):
    """The one-order-a-side rules follow a mid swinging 3 bps by amending on spot: one bid
    and one ask for the whole run, so neither side is empty between cancel and confirm."""
    cls, config = _configs("BTCUSDT.BINANCE")[rule]
    strategy = cls(config)
    mids = [MID * (1 + 0.0003 * math.sin(i / 3)) for i in range(40)]
    engine = _spot_grid_run(strategy, mids, btc=0)
    assert strategy._quoter.amended > 0
    assert len(_limits(engine)) == 2


def test_a_spot_grid_requotes_past_a_stock_order_still_in_flight():
    """A market stock or rebalance order is working until its fill arrives, and has no price.
    The grid sorted its working orders by price and raised on it every second on demo,
    quoting nothing. With only the market order working, every rung is still to place."""
    from types import SimpleNamespace

    strategy = _spot_grid()
    _spot_grid_run(strategy, _wiggle(30), btc=0)
    market = SimpleNamespace(
        side=OrderSide.BUY, order_type=OrderType.MARKET, is_open=True, is_pending_cancel=False
    )
    strategy._working = lambda: [market]
    wanted = [(OrderSide.BUY, MID * 0.99), (OrderSide.SELL, MID * 1.01)]
    assert strategy._move(wanted) == wanted


@pytest.mark.parametrize(
    ("ask", "wallet_free", "sells"),
    [
        ("0.6", "0.4", ["0.4", "0.6"]),
        ("0.6", "1.0", ["0.4", "0.6"]),
        (None, "1.0", ["1.0"]),
    ],
    ids=["locked-reported", "locked-unreported", "no-ask"],
)
def test_a_stopping_spot_maker_also_sells_what_its_own_asks_lock(
    monkeypatch, ask, wallet_free, sells
):
    """Stopping, the free coin is sold and, as a second order, the 0.6 an ask still locks.
    Bybit's wallet shows no coin locked by a resting ask: on demo a sell for the whole
    holding was refused whole and the stock stayed. With no ask - the control - one sell."""
    from types import SimpleNamespace

    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    from till_infinity.strategies.mm import _quoting

    inst = TestInstrumentProvider.btcusdt_binance()
    position = SimpleNamespace(
        is_long=True, instrument_id=inst.id, id="P-1", avg_px_open=MID,
        quantity=inst.make_qty(Decimal("1.0")),
    )  # fmt: skip
    asks = [] if ask is None else [
        SimpleNamespace(side=OrderSide.SELL, order_type=OrderType.LIMIT,
                        leaves_qty=inst.make_qty(Decimal(ask)))
    ]  # fmt: skip
    sent: list = []
    cache = SimpleNamespace(
        instrument=lambda iid: inst,
        orders_open=lambda **kw: asks,
        positions_open=lambda **kw: [position],
    )
    factory = SimpleNamespace(market=lambda **kw: kw)
    strategy = SimpleNamespace(
        cache=cache, id="S", order_factory=factory,
        submit_order=lambda order, position_id=None: sent.append(order["quantity"]),
    )  # fmt: skip
    monkeypatch.setattr(_quoting._spot, "spot", lambda s, i: True)
    monkeypatch.setattr(_quoting._spot, "holding", lambda p: Decimal("1.0"))
    free = inst.make_qty(Decimal(wallet_free))
    monkeypatch.setattr(_quoting._spot, "sellable", lambda s, p: free)
    _quoting.close_all(strategy, inst.id)
    assert sent == [inst.make_qty(Decimal(q)) for q in sells]


@pytest.mark.parametrize("rule", RULES)
def test_a_spot_maker_holding_its_stock_reads_flat(rule):
    """On spot the stock is held on purpose, so a model reads its distance from it. Read as
    a position, 0.2 BTC was 20 quote sizes long to Avellaneda-Stoikov on demo, its bid 15%
    under the mid. The bid and ask straddle the mid within 1% each; at this fixture's
    scale the stock read as a position moves microprice's quotes past that, the others less."""
    cls, config = _configs("BTCUSDT.BINANCE")[rule]
    strategy = cls(config)
    mids = [MID * (1 + 0.0003 * math.sin(i / 3)) for i in range(40)]
    engine = _spot_grid_run(strategy, mids, btc=0)
    buys, sells = _both_at(engine, 38)
    assert buys
    assert sells
    assert min(buys) > MID * 0.99
    assert max(sells) < MID * 1.01


def _outside(bid: float, ask: float):
    from types import SimpleNamespace

    from till_infinity.strategies.mm._quoting import Quote, Quoter

    book = SimpleNamespace(best_bid_price=lambda: 100.0, best_ask_price=lambda: 100.2)
    cache = SimpleNamespace(order_book=lambda _id: book, get=lambda _key: None)
    quoter = Quoter.__new__(Quoter)
    clock = SimpleNamespace(timestamp_ns=lambda: 0)
    quoter._strategy = SimpleNamespace(cache=cache, id="MM-X", clock=clock)
    quoter.out = quoter._refused_ns = {OrderSide.BUY: 0, OrderSide.SELL: 0}
    quoter.deferred = set()
    quoter._working = lambda side: []
    quoter._instrument = SimpleNamespace(
        id="X", price_increment=Decimal("0.1"), make_qty=lambda q: q
    )  # fmt: skip
    quoter.stock = SimpleNamespace(ready=lambda _mid, *_, **__: True, size=Decimal(1))
    quoter._side = lambda side, cancel: None
    quoter.place(Quote(bid, ask))
    return round(quoter._wanted.bid, 6), round(quoter._wanted.ask, 6)


def test_a_spot_quote_that_would_cross_the_book_is_held_a_tick_outside_it():
    """A post-only quote through the book is rejected whole: on demo glft's BIRB ask, at the
    model's price under the best bid, was refused 15 times and the side stood empty."""
    assert _outside(99.9, 100.0) == (99.9, 100.1)
    assert _outside(100.3, 100.5) == (100.1, 100.5)


def test_a_spot_quote_outside_the_book_is_left_where_the_model_put_it():
    """The control: a quote that does not cross is not moved."""
    assert _outside(99.8, 100.4) == (99.8, 100.4)


def test_a_leaving_spot_maker_sells_only_its_own_coin_never_carry_s(monkeypatch):
    """Carry and a maker on one spot coin share one wallet: 10 BTC of carry's and 1 of the
    maker's, all 11 free. A maker standing aside sells its own 1 against its own position;
    selling the wallet's free coin would sell the coin carry's short perp is hedged with."""
    from types import SimpleNamespace

    from nautilus_trader.cache.cache import Cache
    from nautilus_trader.common.component import TestClock
    from nautilus_trader.common.factories import OrderFactory
    from nautilus_trader.model.enums import OmsType
    from nautilus_trader.model.identifiers import PositionId, StrategyId, TradeId, TraderId
    from nautilus_trader.model.objects import Price, Quantity
    from nautilus_trader.model.position import Position
    from nautilus_trader.test_kit.providers import TestInstrumentProvider
    from nautilus_trader.test_kit.stubs.events import TestEventStubs

    from till_infinity.strategies.mm import _quoting

    inst = TestInstrumentProvider.btcusdt_binance()
    cache = Cache(database=None)
    cache.add_instrument(inst)
    for owner, qty in (("Carry-BTCUSDT_CRY", "10.000000"), ("Glft-BTCUSDT_GLF", "1.000000")):
        order = OrderFactory(TraderId("T-001"), StrategyId(owner), TestClock()).market(
            inst.id, OrderSide.BUY, Quantity.from_str(qty)
        )
        fill = TestEventStubs.order_filled(
            order, inst, strategy_id=StrategyId(owner), position_id=PositionId(f"P-{owner}"),
            last_px=Price.from_str("50000.00"), trade_id=TradeId(f"T-{owner}"),
        )  # fmt: skip
        cache.add_position(Position(inst, fill), OmsType.NETTING)
    sent: list = []
    strategy = SimpleNamespace(
        cache=cache, id=StrategyId("Glft-BTCUSDT_GLF"),
        order_factory=SimpleNamespace(market=lambda **kw: kw),
        submit_order=lambda order, position_id=None: sent.append((order, position_id)),
    )  # fmt: skip
    monkeypatch.setattr(_quoting._spot, "spot", lambda s, i: True)
    monkeypatch.setattr(_quoting._spot, "sellable", lambda s, p: inst.make_qty(Decimal("11")))
    _quoting.close_all(strategy, inst.id)
    assert [(o["quantity"], str(pid)) for o, pid in sent] == [
        (inst.make_qty(Decimal("1")), "P-Glft-BTCUSDT_GLF")
    ]
