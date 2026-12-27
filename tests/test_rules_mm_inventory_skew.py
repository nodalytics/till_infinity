"""`inventory_skew` on simulated spot: its fee floor per side, its inventory cap, its maker
restock, its idle pause and its post-only refusals; and one market maker a scanned coin."""

from __future__ import annotations

import itertools
from decimal import Decimal

import pytest
from nautilus_trader.model.enums import LiquiditySide, OrderSide, OrderStatus, OrderType
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import InstrumentId
from test_rules_mm import (
    MID,
    T0,
    _book,
    _resting,
    _run,
    _sides,
    _skew_config,
    _spot_grid_run,
    _trend,
    _wiggle,
)
from test_rules_mm_guard import _path

from till_infinity.strategies.mm import inventory_skew
from till_infinity.strategies.mm._quoting import Quote, Top
from till_infinity.strategies.mm.inventory_skew import InventorySkew

SPOT = InstrumentId.from_str("BTCUSDT.BINANCE")


@pytest.fixture(autouse=True)
def _unphased(monkeypatch):
    """These scenarios are timed to the second a snapshot lands, so each desk's timer fires on
    those seconds; `test_mm_amend_rate.py` covers the phase."""
    from till_infinity.strategies.mm import _quoting

    monkeypatch.setattr(_quoting, "phase_ns", lambda strategy, interval_ns: 0)


@pytest.fixture(autouse=True)
def _share(monkeypatch, tmp_path):
    monkeypatch.delenv("TRADING_MM_SPOT_SHARE", raising=False)
    monkeypatch.setenv("TILL_MM_LOSS_OUT", str(tmp_path / "mm-loss-out.json"))


def _spot(**fields) -> InventorySkew:
    return InventorySkew(_skew_config(instrument_id=SPOT, **fields))


def _held(engine) -> tuple[Decimal, Decimal]:
    """This desk's coin after its last fill, and the most it ever held."""
    fills = sorted((o for o in engine.cache.orders() if o.filled_qty > 0), key=lambda o: o.ts_last)
    running, peak = Decimal(0), Decimal(0)
    for order in fills:
        running += order.filled_qty.as_decimal() * (1 if order.side == OrderSide.BUY else -1)
        peak = max(peak, running)
    return running, peak


def _quotes(engine):
    return [o for o in engine.cache.orders() if InventorySkew._quote(o)]


@pytest.mark.parametrize(("margin", "nearest"), [(0.002, 0.002), (0.0, 0.00125)])
def test_a_fully_skewed_side_still_rests_twenty_bps_from_the_mid_on_spot(margin, nearest):
    """Long by the whole stock the ask is pulled to half of its 25 bps, 12.5 bps, inside the
    0.1% maker fee plus 10 bps. Each side is held 20 bps out on its own; a pair floor alone
    would only keep the two 40 bps apart. With no margin - the control - the skew shows."""

    class Long(InventorySkew):
        def _get_position(self):
            return self._threshold()

    strategy = Long(
        _skew_config(
            instrument_id=SPOT,
            spread_pct=Decimal("0.005"),
            fee_margin=margin,
            rebalance_wait_seconds=None,
        )
    )
    engine = _spot_grid_run(strategy, [MID] * 30, btc=0)
    buys, sells = _sides(_resting(engine, 28))
    assert (len(buys), len(sells)) == (1, 1)
    assert 1.0 - buys[0] / MID == pytest.approx(0.0025, abs=1e-6)
    assert sells[0] / MID - 1.0 == pytest.approx(nearest, abs=1e-6)


def test_one_sided_fills_never_take_the_holding_past_its_share_of_cash():
    """A falling market fills every bid. The holding - stock plus filled bids - must stop at
    `SpotStock.bound`, whose cost at the sizing mid is inside 2% of the free 1,000,000 USDT,
    and then be trimmed. That fills reached the bound is the control: a cap never reached
    would pass vacuously."""
    strategy = _spot(spread_pct=Decimal("0.004"), guard_drop=None)
    engine = _spot_grid_run(strategy, _trend(-1), usdt=1_000_000.0, btc=0)
    stock = strategy._quoter.stock
    _, peak = _held(engine)
    assert stock.bound() * Decimal(MID) <= Decimal("0.02") * Decimal(1_000_000)
    assert peak == stock.bound(), "the fills never reached the cap"
    assert stock.counts["rebalance_sell"] > 0


def test_a_rising_market_never_sells_coin_this_desk_did_not_buy():
    """Every ask fills on the way up; spot cannot short, so the holding never goes below zero
    and the stock is bought back before the next ask."""
    strategy = _spot(spread_pct=Decimal("0.004"))
    engine = _spot_grid_run(strategy, _trend(1), btc=10)
    last, _ = _held(engine)
    assert [o for o in _quotes(engine) if o.side == OrderSide.SELL and o.filled_qty > 0]
    assert strategy._quoter.stock.counts["rebalance_buy"] > 0
    assert last >= 0


class _Recording(InventorySkew):
    def submit_order(self, order, *args, **kwargs):
        if getattr(self, "sent", None) is not None:
            self.sent.append(order)
            return
        super().submit_order(order, *args, **kwargs)


@pytest.mark.parametrize(("over", "sent"), [(1, 0), (0, 1)], ids=["past", "at"])
def test_a_bid_re_placed_on_a_cancel_never_buys_past_the_bound(over, sent):
    """A cancel confirmed re-places its side before the stock is checked again, so a partly
    filled bid could be replaced in full on top of its fill. Holding one lot more than room
    for one quote, nothing is sent; holding exactly that room - the control - the bid goes."""
    strategy = _Recording(_skew_config(instrument_id=SPOT, rebalance_wait_seconds=None))
    _spot_grid_run(strategy, _wiggle(10), btc=0)
    quoter = strategy._quoter
    stock = quoter.stock
    lot = strategy.instrument.size_increment.as_decimal()
    held = stock.bound() - stock.size + over * lot
    stock.held = lambda: held
    strategy.sent = []
    quoter._wanted = Quote(MID - 100.0, MID + 100.0)
    quoter.on_canceled(OrderSide.BUY)
    assert len(strategy.sent) == sent


def _steps(direction: int) -> list[float]:
    """Still, four 1% steps that fill a bid each, then a 1.0-wide wiggle at the new level."""
    mids = _wiggle(20)
    for s in range(16):
        mids.append(mids[-1] * (1 + direction * 0.01) if s % 4 == 0 else mids[-1])
    return mids + [mids[-1] + m - MID for m in _wiggle(60)]


def _rebalances(engine):
    return [o for o in engine.cache.orders() if "MM_REBALANCE_SELL" in (o.tags or [])]


@pytest.mark.parametrize("wait", [1e6, None], ids=["maker", "market"])
def test_a_full_holding_is_trimmed_by_a_maker_order_at_the_touch(wait):
    """At market a trim pays the spread and the taker fee. With a wait it rests post-only at
    the touch and fills as a maker; with `rebalance_wait_seconds=None` - the control - the
    same holding is trimmed at market."""
    strategy = _spot(
        spread_pct=Decimal("0.004"),
        rebalance_wait_seconds=wait,
        rebalance_max_drift=1.0,
        guard_drop=None,
    )
    engine = _spot_grid_run(strategy, _steps(-1), btc=0)
    trims = _rebalances(engine)
    assert trims, "the holding never reached the bound"
    assert all(o.filled_qty > 0 for o in trims)
    if wait is None:
        assert {o.order_type for o in trims} == {OrderType.MARKET}
        return
    assert {o.order_type for o in trims} == {OrderType.LIMIT}
    assert all(o.is_post_only for o in trims)
    liquidity = {e.liquidity_side for o in trims for e in o.events if isinstance(e, OrderFilled)}
    assert liquidity == {LiquiditySide.MAKER}


def _idle(**fields) -> InventorySkew:
    base = {
        "rebalance_wait_seconds": None,
        "idle_requote_seconds": 20.0,
        "idle_requotes_before_pause": 2,
        "idle_pause_seconds": 60.0,
    }
    return _spot(**{**base, **fields})


def test_quotes_nobody_fills_come_out_for_the_pause_and_the_stock_stays():
    """On a still book nothing fills: after two idle periods of 20 s and a third due, the
    quotes come out for 60 s, the stock is kept and nothing at market sells it, then quotes
    rest again. With the timer off - the control - quotes rest the whole time."""
    strategy = _idle()
    engine = _spot_grid_run(strategy, [MID] * 200, btc=0)
    assert strategy.counts["idle_pauses"] >= 1
    paused = {s for s in range(5, 195) if not _sides(_resting(engine, s))[0]}
    assert paused, "no second without a bid"
    first = end = min(paused)
    while end + 1 in paused:
        end += 1
    assert end - first + 1 >= 59
    assert not [o for o in engine.cache.orders() if o.side == OrderSide.SELL and o.filled_qty > 0]
    assert _sides(_resting(engine, end + 5))[0], "quotes never came back"

    off = _idle(idle_requote_seconds=None)
    engine = _spot_grid_run(off, [MID] * 200, btc=0)
    assert off.counts["idle_pauses"] == 0
    assert all(_sides(_resting(engine, s))[0] for s in range(10, 195))


@pytest.mark.parametrize(("ahead", "refused"), [(0.22, 2), (0.0, 0)], ids=["ahead", "level"])
def test_a_refused_quote_steps_a_tick_out_rather_than_waiting_for_the_next_refresh(ahead, refused):
    """On demo the node prices from a feed a tick or two off the venue's own book, so a bid at
    the feed's touch is refused for taking. Fed a book 0.22 above the venue's, the bid is
    refused twice, one tick lower each time, then rests - within the same refresh, never at
    market. A feed that agrees - the control - is refused nothing."""

    def feed(book):
        at = inventory_skew_top(book)
        return at and Top(at.bid + ahead, at.ask + ahead, at.bid_size, at.ask_size)

    class Ahead(InventorySkew):
        def on_order_book_deltas(self, deltas):
            super().on_order_book_deltas(deltas)
            if self._current_mid is not None and ahead:
                self._current_mid += Decimal(200)

    inventory_skew_top = inventory_skew.top
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(inventory_skew, "top", feed)
        strategy = Ahead(_skew_config(quote_interval_seconds=30))
        engine = _run(strategy, _book([MID] * 45))
    bids = sorted(
        (o for o in engine.cache.orders() if o.side == OrderSide.BUY), key=lambda o: o.ts_init
    )
    rejected = [o for o in bids if o.status == OrderStatus.REJECTED]
    assert len(rejected) == refused
    assert all(o.order_type == OrderType.LIMIT and o.is_post_only for o in bids)
    if refused:
        ask = MID + 0.1
        prices = [float(o.price) - ask for o in bids[: refused + 1]]
        assert prices == pytest.approx([0.1, 0.0, -0.1])
        assert bids[refused].status != OrderStatus.REJECTED
        assert bids[refused].ts_init < (T0 + 45) * 1_000_000_000


def test_each_scanned_coin_gets_one_market_maker(monkeypatch):
    """Two market makers on one spot coin share its wallet and fill against each other. With
    `grid_mm` and `inventory_skew` both scanned, every coin builds one of them, the same one
    on every call, and both get coins. `every=True` - the control - builds both."""
    from till_infinity.node import desks

    for name in [k for k in desks.os.environ if k.startswith(("TRADING_", "TILL_"))]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TRADING_VENUES", "BINANCE")
    monkeypatch.setenv("TRADING_STRATEGIES", "grid_mm inventory_skew")
    monkeypatch.setenv("TRADING_SCAN_MM_BINANCE", "1")
    monkeypatch.setenv("TRADING_SCAN_MM_RULES", "grid_mm,inventory_skew")
    coins = [f"C{n}USDT" for n in range(40)]
    rules = {}
    for coin in coins:
        built = desks.for_symbol("BINANCE", coin, desks.MM)
        assert len(built) == 1, coin
        assert [str(s.id) for s in desks.for_symbol("BINANCE", coin, desks.MM)] == [
            str(built[0].id)
        ]
        rules[coin] = type(built[0]).__name__
        assert len(desks.for_symbol("BINANCE", coin, desks.MM, every=True)) == 2
    assert set(rules.values()) == {"GridMm", "InventorySkew"}


# ------------------------------------------------------------------ fall guard and loss limit


def _guarded(**fields) -> InventorySkew:
    return _spot(rebalance_wait_seconds=None, **fields)


def _bid_ask_at(engine, second: int) -> tuple[int, int]:
    buys, sells = _sides([o for o in _resting(engine, second) if InventorySkew._quote(o)])
    return len(buys), len(sells)


def _sold_out(engine):
    """Market sells with no `MM_` tag: `close_all`'s, which is how the limit sells out."""
    return [
        o
        for o in engine.cache.orders()
        if o.side == OrderSide.SELL and o.order_type == OrderType.MARKET and not o.tags
    ]


def _slide() -> list[float]:
    """Still for 20 s, then 0.1% down every 4 s to 4%: each step is inside the 20 bps the bid
    rests out, so no bid fills and one is resting when the guard trips, near 3.05%."""
    mids = _wiggle(20)
    for s in range(160):
        mids.append(mids[-1] * 0.999 if s % 4 == 0 else mids[-1])
    return mids + [mids[-1]] * 20


def test_a_four_percent_fall_drops_the_bid_and_keeps_the_ask():
    """Past 3% under the hour's high the bid comes out unfilled and stays out down to 4%,
    while the ask keeps resting to sell the stock. With the guard off - the control - the
    same path still rests a bid at the end, so its absence is the guard and not the bound."""
    mids = _slide()
    guarded = _guarded()
    engine = _spot_grid_run(guarded, mids, btc=0)
    assert guarded.counts["fall_guard"] == 1
    trip = next(s for s, m in enumerate(mids) if m < MID * 0.97)
    assert _bid_ask_at(engine, trip - 1) == (1, 1), "no bid rested before the trip"
    assert not [o for o in _quotes(engine) if o.side == OrderSide.BUY and o.filled_qty > 0]
    for second in range(trip + 3, len(mids) - 2):
        assert _bid_ask_at(engine, second) == (0, 1), second

    off = _guarded(guard_drop=None)
    engine = _spot_grid_run(off, mids, btc=0)
    assert off.counts["fall_guard"] == 0
    assert _bid_ask_at(engine, len(mids) - 3) == (1, 1)


def test_a_desk_sold_out_while_the_guard_is_on_does_not_restock():
    """After a 4.9% fall a bounce in 0.3% steps fills the ask until the stock is gone, the mid
    still more than 2% under its high. The guard is on, so no restock buys. With the guard
    off - the control - the same bounce restocks with a rebalance buy."""
    mids = _path(5, (0.003,) * 9)
    guarded = _guarded()
    engine = _spot_grid_run(guarded, mids, btc=0)
    assert guarded.fall.on
    assert guarded._quoter.stock.ask_qty(mids[-1]) == 0, "the ask never sold the stock out"
    assert [o for o in engine.cache.orders() if "MM_REBALANCE_BUY" in (o.tags or [])] == []

    off = _guarded(guard_drop=None)
    engine = _spot_grid_run(off, mids, btc=0)
    assert [o for o in engine.cache.orders() if "MM_REBALANCE_BUY" in (o.tags or [])]


@pytest.mark.parametrize(
    ("fraction", "trips"), [(1e-4, True), (1e-3, False)], ids=["over", "under"]
)
def test_past_the_loss_limit_the_desk_sells_out_and_stays_out(fraction, trips):
    """A 2% fall costs the desk past $100 on its stock and filled bids. At 1e-4 of the
    1,000,000 USDT it sized from it sells the coin at market and sends nothing more for the
    rest of the run. At 1e-3, $1,000 - the control - it keeps quoting."""
    mids = _path(2)
    strategy = _guarded(guard_drop=None, loss_limit_fraction=fraction)
    engine = _spot_grid_run(strategy, mids, btc=0)
    assert strategy.loss.base == 1_000_000.0
    if not trips:
        assert strategy.counts["loss_limit"] == 0
        assert _sold_out(engine) == []
        assert any(_bid_ask_at(engine, len(mids) - 3))
        return
    assert strategy.counts["loss_limit"] == 1
    sells = _sold_out(engine)
    assert sells
    assert all(o.status == OrderStatus.FILLED for o in sells)
    assert strategy._quoter.stock.held() == 0
    tripped = min(o.ts_init for o in sells)
    assert not [o for o in engine.cache.orders() if o.ts_init > tripped and o not in sells]
    assert all(o.ts_last <= tripped for o in _quotes(engine))


@pytest.mark.parametrize("guard", [0.03, None], ids=["guarded", "unguarded"])
def test_a_cooloff_ending_on_a_coin_still_falling_sends_no_buy(guard):
    """The limit trips early in a 3.9% fall and the 60 s cool-off ends with the coin down
    past the guard's trip. The guard is read on the tick the cool-off ends, before any
    restock, so no buy follows the sell-out. Unguarded - the control - the desk restocks."""
    mids = _path(4, tail=100)
    strategy = _guarded(guard_drop=guard, loss_limit_fraction=1e-4, loss_cooloff_seconds=60.0)
    engine = _spot_grid_run(strategy, mids, btc=0)
    assert strategy.counts["loss_limit"] == 1
    tripped = min(o.ts_init for o in _sold_out(engine))
    assert tripped < (T0 + 30) * 1_000_000_000, "the limit tripped after the fall"
    buys = [o for o in engine.cache.orders() if o.side == OrderSide.BUY and o.ts_init > tripped]
    assert bool(buys) == (guard is None)


def _book_requote(**fields) -> InventorySkew:
    base = {
        "spread_pct": Decimal("0.006"),
        "quote_interval_seconds": 30,
        "rebalance_wait_seconds": None,
        "guard_drop": None,
        "idle_requote_seconds": None,
        "requote_threshold": 0.001,
        "requote_min_seconds": 5.0,
    }
    return _spot(**{**base, **fields})


def _updates(engine, side: OrderSide) -> list[float]:
    """Seconds at which a quote on `side` was amended."""
    return sorted(
        e.ts_event / 1e9 - T0
        for o in _quotes(engine)
        if o.side == side
        for e in o.events
        if type(e).__name__ == "OrderUpdated"
    )


@pytest.mark.parametrize(("threshold", "bid"), [(0.001, MID * 1.0015), (None, MID)])
def test_a_moved_mid_re_prices_the_quotes_before_the_timer(threshold, bid):
    """Quotes priced every 30 s filled 6-13 bp from the mid against 30 bp asked, because the
    mid had moved since. The mid steps 15 bp at second 70, past the 10 bp threshold: both
    sides are amended at once to rest 30 bp from the new mid. With the threshold off - the
    control - the bid still rests 30 bp under the old mid at second 88."""
    strategy = _book_requote(requote_threshold=threshold)
    engine = _spot_grid_run(strategy, [MID] * 70 + [MID * 1.0015] * 19, btc=0)
    (resting,) = [o for o in _quotes(engine) if o.side == OrderSide.BUY]
    assert float(resting.price) == pytest.approx(bid * (1 - 0.003), abs=0.01)
    if threshold:
        assert _updates(engine, OrderSide.BUY) == [70.0]
        assert _updates(engine, OrderSide.SELL) == [70.0]


@pytest.mark.parametrize("least", [5.0, 1.0])
def test_a_jittering_mid_amends_a_side_at_most_once_per_requote_min_seconds(least):
    """Bybit spot rates orders per account, and every coin quoted shares it. A mid flipping
    12 bp every second for a minute crosses the threshold every second; at 5 s apart the bid
    is amended 11 times, never twice inside 5 s. At 1 s apart - the control - it is amended
    59 times, so the minimum is what holds it."""
    mids = [MID] * 60 + [MID * (1.0012 if s % 2 else 1.0) for s in range(60)]
    strategy = _book_requote(requote_min_seconds=least)
    engine = _spot_grid_run(strategy, mids, btc=0)
    amended = _updates(engine, OrderSide.BUY)
    gaps = [b - a for a, b in itertools.pairwise(amended)]
    assert len(amended) >= 10
    if least == 5.0:
        assert min(gaps) >= 5.0
        assert len(amended) <= 13
    else:
        assert len(amended) > 40


def test_the_book_requote_defaults_stay_under_the_shared_rate_limit():
    """Eleven coins re-quoting at 10 bp and 5 s drew Bybit's rate-limit refusals in prod; the
    defaults are 20 bp and 15 s, a third of the amends. The tests above pin the mechanism."""
    from till_infinity.strategies.mm.inventory_skew import InventorySkewConfig

    fields = InventorySkewConfig.__struct_fields__
    defaults = dict(
        zip(
            fields[-len(InventorySkewConfig.__struct_defaults__) :],
            InventorySkewConfig.__struct_defaults__,
            strict=True,
        )
    )
    assert defaults["requote_threshold"] == 0.002
    assert defaults["requote_min_seconds"] == 15.0
