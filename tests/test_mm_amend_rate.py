"""Eleven spot market makers on one account must not burst past the venue's request rate.

Every `inventory_skew` desk started together set its 30 s timer on the same tick, so each
refresh amended 22 orders in one instant; Bybit refused the excess with "10006 Too many
visits" on an account another book trades too. Three things hold it, each pinned here: a
desk's timer has its own phase, an unchanged quote sends no amend, and every amend and
submit draws on the node's `pace`.
"""

from __future__ import annotations

import random
from decimal import Decimal

import pytest
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from test_rules_mm import MID, T0, _book, _resting, _skew_config

from till_infinity.strategies.mm import _quoting
from till_infinity.strategies.mm._quoting import Pace
from till_infinity.strategies.mm.grid_mm import GridMm, GridMmConfig
from till_infinity.strategies.mm.inventory_skew import InventorySkew

RATE = "10/00:00:01"
NS = 1_000_000_000
SPOT = InstrumentId.from_str("BTCUSDT.BINANCE")
DESKS = 11
SECONDS = 300


@pytest.fixture(autouse=True)
def _rate(monkeypatch, tmp_path):
    monkeypatch.setenv("RISK_ORDER_RATE", RATE)
    monkeypatch.setenv("TILL_MM_LOSS_OUT", str(tmp_path / "mm-loss-out.json"))
    monkeypatch.delenv("TRADING_MM_SPOT_SHARE", raising=False)
    monkeypatch.setattr(_quoting, "_PACES", {})


def _counted(cls):
    """`cls` recording the time of every order command it sends, and of every timer."""

    class Counted(cls):
        def __init__(self, config, sent):
            super().__init__(config)
            self.sent = sent
            self.fired: list[int] = []

        def submit_order(self, order, *args, **kwargs):
            self.sent.append(("submit", self.clock.timestamp_ns()))
            super().submit_order(order, *args, **kwargs)

        def modify_order(self, order, *args, **kwargs):
            self.sent.append(("modify", self.clock.timestamp_ns()))
            super().modify_order(order, *args, **kwargs)

        def cancel_order(self, order, *args, **kwargs):
            self.sent.append(("cancel", self.clock.timestamp_ns()))
            super().cancel_order(order, *args, **kwargs)

    for name in ("_on_quote_timer", "_on_timer"):
        if hasattr(cls, name):

            def fire(self, event, _name=name):
                self.fired.append(self.clock.timestamp_ns())
                getattr(cls, _name)(self, event)

            setattr(Counted, name, fire)
    return Counted


def _skews(n: int, sent: list, **fields) -> list:
    """`n` inventory_skew desks at the production defaults, a 30 s timer and no idle pause."""
    base = {
        "instrument_id": SPOT,
        "spread_pct": Decimal("0.006"),
        "quote_interval_seconds": 30,
        "requote_threshold": 0.002,
        "requote_min_seconds": 15.0,
        "guard_drop": None,
        "idle_requote_seconds": None,
        "rebalance_wait_seconds": None,
    }
    cls = _counted(InventorySkew)
    return [
        cls(_skew_config(**{**base, **fields, "order_id_tag": f"C{i:02d}"}), sent) for i in range(n)
    ]


def _grids(n: int, sent: list, **fields) -> list:
    """`n` spot grids of three rungs a side, a fixed 20 bp step."""
    base = {
        "instrument_id": SPOT,
        "trade_size": Decimal("0.010"),
        "max_inventory": Decimal("1"),
        "step_vol_multiplier": 0.0,
        "idle_requote_seconds": None,
        "rebalance_wait_seconds": None,
        "guard_drop": None,
        "close_positions_on_stop": False,
    }
    cls = _counted(GridMm)
    return [
        cls(GridMmConfig(**{**base, **fields, "order_id_tag": f"G{i:02d}"}), sent) for i in range(n)
    ]


def _walk(seconds: int, seed: int = 11) -> list[float]:
    """A mid moving 0.5 to 3 a second on 50,000: every 30 s refresh lands a few ticks from
    the last, and the 20 bp book re-quote almost never fires - the timer path, as in prod."""
    rng = random.Random(seed)
    mids = [MID]
    for _ in range(seconds - 1):
        mids.append(round(mids[-1] + rng.choice((-1, 1)) * rng.uniform(0.5, 3.0), 2))
    return mids


def _run(desks, mids):
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig, RiskEngineConfig
    from nautilus_trader.model.currencies import USDT
    from nautilus_trader.model.enums import AccountType, BookType, OmsType
    from nautilus_trader.model.objects import Money
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    inst = TestInstrumentProvider.btcusdt_binance()
    engine = BacktestEngine(
        BacktestEngineConfig(
            trader_id="TEST-001",
            logging=LoggingConfig(log_level="ERROR"),
            risk_engine=RiskEngineConfig(max_order_submit_rate=RATE),
        )
    )
    engine.add_venue(
        venue=inst.id.venue,
        oms_type=OmsType.NETTING,
        account_type=AccountType.CASH,
        base_currency=None,
        starting_balances=[Money(1_000_000, USDT)],
        book_type=BookType.L2_MBP,
    )
    engine.add_instrument(inst)
    engine.add_data(_book(mids, inst=inst))
    for desk in desks:
        engine.add_strategy(desk)
    engine.run()
    return engine


def _busiest_second(sent) -> int:
    at = sorted(t for _, t in sent)
    return max((sum(1 for t in at[i:] if t - s < NS) for i, s in enumerate(at)), default=0)


def _bare_seconds(engine, desks) -> list:
    """(desk, second) pairs with a side unquoted, after the desk's first two-sided second."""
    bare, both = [], set()
    for second in range(SECONDS - 1):
        resting = _resting(engine, second)
        for desk in desks:
            sides = {o.side for o in resting if o.strategy_id == desk.id and desk._quote(o)}
            if sides == {OrderSide.BUY, OrderSide.SELL}:
                both.add(desk.id)
            elif desk.id in both:
                bare.append((str(desk.id), second))
    assert both == {desk.id for desk in desks}, "a desk never quoted both sides"
    return bare


def _aligned(monkeypatch):
    monkeypatch.setattr(_quoting, "phase_ns", lambda strategy, interval_ns: 0)


@pytest.mark.parametrize("phased", [True, False], ids=["phased", "aligned"])
def test_eleven_desks_send_no_more_than_six_order_commands_in_any_second(monkeypatch, phased):
    """Eleven desks quote a walking mid for five minutes: no second carries more than the
    pace's six order commands, and no desk once quoting is left with a side unquoted.
    `aligned` gives every desk the same phase - two coins whose hashes collide, at worst all
    of them - so the pace alone must hold the 22 amends a refresh wants; it defers some."""
    if not phased:
        _aligned(monkeypatch)
    sent: list = []
    desks = _skews(DESKS, sent)
    engine = _run(desks, _walk(SECONDS))
    amends = sum(1 for kind, _ in sent if kind == "modify")
    assert amends >= DESKS * 2 * 4, "too few amends for the rate to be tested"
    assert _busiest_second(sent) <= 6
    assert _bare_seconds(engine, desks) == []
    if not phased:
        assert sum(d._quoter.paced for d in desks) > 0, "the pace never engaged"


def _first_quotes(engine, desk) -> dict:
    quotes = [o for o in engine.cache.orders(strategy_id=desk.id) if desk._quote(o)]
    sides = (OrderSide.BUY, OrderSide.SELL)
    return {side: min(o.ts_init for o in quotes if o.side == side) for side in sides}


def _hog(until: int):
    """Another desk on the node holding the pace one short of full until `until` seconds."""
    from nautilus_trader.model.enums import BookType
    from nautilus_trader.trading.strategy import Strategy

    class Hog(Strategy):
        def on_start(self):
            self.subscribe_order_book_deltas(SPOT, book_type=BookType.L2_MBP)

        def on_order_book_deltas(self, _deltas):
            now = self.clock.timestamp_ns()
            if now < (T0 + until) * NS:
                window = _quoting.pace(self)
                window.take(0, now)
                window.take(max(0, window.limit - 1 - len(window.sent)), now)

    return Hog()


def test_a_desk_s_first_bid_and_ask_wait_for_two_free_slots(monkeypatch):
    """With one slot free a desk's first bid and ask both wait, and go up together once two
    are: one alone would rest a bid with no ask. The pace held the desk back, so the one free
    slot was offered to it."""
    _aligned(monkeypatch)
    sent: list = []
    (desk,) = _skews(1, sent)
    engine = _run([_hog(until=100), desk], _walk(160))
    assert desk._quoter.paced > 0, "the pace never held the desk back"
    first = _first_quotes(engine, desk)
    assert first[OrderSide.BUY] == first[OrderSide.SELL]
    assert first[OrderSide.BUY] >= (T0 + 100) * NS


def test_a_deferred_amend_is_sent_on_the_next_book_update(monkeypatch):
    """A desk whose amend the pace held back keeps its order resting and moves it on a later
    book update, not on its next 30 s refresh: by the run's end every quote rests where the
    last refresh priced it, though aligned desks deferred amends at every refresh."""
    _aligned(monkeypatch)
    sent: list = []
    desks = _skews(DESKS, sent)
    engine = _run(desks, _walk(SECONDS))
    assert sum(d._quoter.paced for d in desks) > 0
    resting = _resting(engine, SECONDS - 2)
    stale = []
    for desk in desks:
        wanted = desk._quoter._wanted
        for side, want in ((OrderSide.BUY, wanted.bid), (OrderSide.SELL, wanted.ask)):
            (order,) = [o for o in resting if o.strategy_id == desk.id and o.side == side]
            if order.price != desk.instrument.make_price(want):
                stale.append((str(desk.id), side.name, float(order.price), want))
    assert stale == []


def test_without_the_phase_or_the_pace_a_refresh_bursts(monkeypatch):
    """The control, the production incident: every timer on one tick and every amend
    granted, a refresh sends both sides of all eleven desks in the same instant."""
    _aligned(monkeypatch)
    monkeypatch.setattr(Pace, "take", lambda self, n, now, keep=0: n)
    sent: list = []
    _run(_skews(DESKS, sent), _walk(SECONDS))
    assert _busiest_second(sent) > 6


@pytest.mark.parametrize("paced", [True, False], ids=["paced", "unpaced"])
def test_eleven_grids_recentring_together_amend_at_most_six_a_second(monkeypatch, paced):
    """A 0.15% jump at 60 s, under every rung's 20 bp, re-centres eleven grids on the same
    tick: up to 66 rungs to move, none filled. Paced,
    no second carries more than six commands and every rung reaches its new price by 90 s;
    the deferred ones move on later ticks rather than being cancelled. Unpaced - the
    control - the same jump sends them in one burst."""
    _aligned(monkeypatch)
    if not paced:
        monkeypatch.setattr(Pace, "take", lambda self, n, now, keep=0: n)
    sent: list = []
    grids = _grids(DESKS, sent, requote_threshold=0.001, requote_rungs=0.0)
    engine = _run(grids, [MID] * 60 + [MID * 1.0015] * 40)
    jump = [t for kind, t in sent if kind == "modify" and t >= (T0 + 60) * NS]
    assert len(jump) >= DESKS * 4
    burst = _busiest_second([("modify", t) for t in jump])
    if not paced:
        assert burst > 6
        return
    assert burst <= 6
    assert _busiest_second(sent) <= 6
    resting = _resting(engine, 90)
    for grid in grids:
        rungs = sorted(o.price for o in resting if o.strategy_id == grid.id)
        wanted = sorted(grid.instrument.make_price(price) for _, price in grid._grid)
        assert rungs == wanted, grid.id


@pytest.mark.parametrize("kind", ["inventory_skew", "grid_mm"])
def test_the_desks_timers_are_spread_across_the_interval(monkeypatch, kind):
    """Eleven desks started together first fire at eleven different times inside their 30 s,
    no more than three in any one second: a hash clusters as chance does, and the pace
    takes the rest. The control, one phase for all, fires all eleven together at 30 s."""
    for aligned in (False, True):
        if aligned:
            _aligned(monkeypatch)
        sent: list = []
        if kind == "grid_mm":
            desks = _grids(DESKS, sent, quote_interval_seconds=30)
        else:
            desks = _skews(DESKS, sent)
        _run(desks, _walk(65))
        first = [d.fired[0] for d in desks]
        assert all(T0 * NS < t <= (T0 + 30) * NS for t in first)
        together = _busiest_second([("timer", t) for t in first])
        if aligned:
            assert set(first) == {(T0 + 30) * NS}
        else:
            assert len(set(first)) == DESKS
            assert together <= 3


@pytest.mark.parametrize("kind", ["inventory_skew", "grid_mm"])
@pytest.mark.parametrize(("moved", "amended"), [(False, False), (True, True)])
def test_an_unchanged_quote_sends_no_amend(kind, moved, amended):
    """A refresh on an unmoved book prices every order where it already rests and must send
    nothing. The control moves the mid 0.6 at 40 s, a few ticks, and the same refresh amends."""
    mids = [MID] * 40 + [MID + (0.6 if moved else 0.0)] * 40
    sent: list = []
    if kind == "grid_mm":
        desk = _counted(GridMm)(
            GridMmConfig(
                instrument_id=SPOT,
                trade_size=Decimal("0.010"),
                max_inventory=Decimal("1"),
                step_vol_multiplier=0.0,
                requote_threshold=0.0,
                requote_rungs=0.0,
                quote_interval_seconds=5,
                idle_requote_seconds=None,
                rebalance_wait_seconds=None,
                close_positions_on_stop=False,
            ),
            sent,
        )
    else:
        (desk,) = _skews(1, sent, quote_interval_seconds=5, requote_threshold=None)
    _run([desk], mids)
    refreshes = sum(1 for t in desk.fired if t > (T0 + 15) * NS)
    assert refreshes >= 10
    modifies = [t for kind_, t in sent if kind_ == "modify"]
    assert bool(modifies) == amended
