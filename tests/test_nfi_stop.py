"""NFI's stop: placed at the fill, held with the trade, gone when NFI exits, kept on a restart.

On the walk `test_rules_nfi` reads, through the production strategies in a backtest engine. The
venue there is a margin account, so the stop rests at the simulated exchange rather than in the
emulator; what is under test is which orders the rule sends and when.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.enums import OrderSide, OrderStatus, OrderType, TriggerType
from nautilus_trader.trading.strategy import Strategy
from test_rules_nfi import VERSIONS, walk

from till_infinity.strategies._sweep import Sweeper, SweeperConfig
from till_infinity.strategies.nfi import _nfi
from till_infinity.strategies.nfi._nfi import STEP, Held
from till_infinity.strategies.nfi.nfi_v2 import NfiV2
from till_infinity.utils import topics

#: v2's first entry on `walk()` is on this candle, and its exit 71 candles later.
FIRST = 2454


def _engine(rows):
    import pandas as pd
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import USDT
    from nautilus_trader.model.data import BarType
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.objects import Money
    from nautilus_trader.persistence.wranglers import BarDataWrangler
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    instrument = TestInstrumentProvider.btcusdt_binance()
    engine.add_venue(
        venue=instrument.id.venue,
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=USDT,
        starting_balances=[Money(10_000_000, USDT)],
    )
    engine.add_instrument(instrument)
    bar_type = BarType.from_str(f"{instrument.id}-5-MINUTE-LAST-EXTERNAL")
    frame = pd.DataFrame(
        [r[1:] for r in rows],
        columns=["open", "high", "low", "close", "volume"],
        index=pd.to_datetime([r[0] + STEP for r in rows], unit="s", utc=True),
    )
    engine.add_data(BarDataWrangler(bar_type, instrument).process(frame))
    return engine, instrument, bar_type


def _run(version="v2", rows=None, cls=None, extra=(), **settings):
    engine, instrument, bar_type = _engine(walk() if rows is None else rows)
    module = VERSIONS[version]
    config = getattr(module, f"Nfi{version.upper()}Config")(
        instrument_id=instrument.id,
        bar_type=bar_type,
        trade_size=Decimal("0.01"),
        risk=0.0,
        **settings,
    )
    strategy = (cls or getattr(module, f"Nfi{version.upper()}"))(config)
    engine.add_strategy(strategy)
    for other in extra:
        engine.add_strategy(other)
    engine.run()
    return engine, strategy


def _stops(engine):
    return [o for o in engine.cache.orders() if o.order_type == OrderType.STOP_MARKET]


def _why(order) -> str:
    return next((t.split("=", 1)[1] for t in order.tags or [] if t.startswith("why=")), "")


def _fills(engine, side):
    filled = (o for o in engine.cache.orders() if o.side == side and o.status == OrderStatus.FILLED)
    return sorted(filled, key=lambda o: o.ts_last)


@pytest.mark.parametrize("version", ["v2", "v3", "v6"])
def test_each_fill_gets_one_stop_the_fraction_below_it(version):
    """Every entry is followed by one reduce-only sell stop at its fill times (1 - fraction).
    Control: at 0, the default, no stop is sent at all - as production traded before."""
    engine, rule = _run(version, stop_fraction=0.5)
    entries = _fills(engine, OrderSide.BUY)
    stops = sorted(_stops(engine), key=lambda o: o.ts_init)
    assert entries
    assert len(stops) == len(entries)
    for entry, stop in zip(entries, stops, strict=True):
        want = rule.instrument.make_price(float(entry.avg_px) * 0.5)
        assert (stop.side, stop.is_reduce_only, stop.trigger_price) == (OrderSide.SELL, True, want)

    off, _ = _run(version)
    assert _stops(off) == []
    assert len(_fills(off, OrderSide.BUY)) == len(entries)


def test_the_atr_stop_reads_the_frames_hourly_atr_at_the_fill():
    """`stop_atr` sets the distance from `atr_1h` at the fill, not from the fraction beside it."""

    class Seen(NfiV2):
        def on_position_opened(self, event) -> None:
            self.seen = getattr(self, "seen", [])
            self.seen.append((float(event.avg_px_open), self.frame.now["atr_1h"]))
            super().on_position_opened(event)

    engine, rule = _run(cls=Seen, stop_fraction=0.9, stop_atr=2.0)
    stops = sorted(_stops(engine), key=lambda o: o.ts_init)
    assert rule.seen
    assert len(stops) == len(rule.seen)
    for (entry, atr), stop in zip(rule.seen, stops, strict=True):
        assert 0 < 2.0 * atr < 0.1 * entry
        assert abs(float(stop.trigger_price) - (entry - 2.0 * atr)) <= 0.01


@pytest.mark.parametrize("held_by", ["venue", "node"])
def test_an_nfi_exit_takes_its_stop_with_it(held_by, monkeypatch):
    """Each trade NFI closes by its own sell leaves no stop working. A stop this node holds, as
    on spot, is cancelled by nobody else, and a reduce-only stop left on a netting venue would
    sell the next position. Each goes at its close, not at the run's end. Control: each stop
    was sent and working until its trade closed."""
    if held_by == "node":
        trigger = {"emulation_trigger": TriggerType.LAST_PRICE}
        monkeypatch.setattr(_nfi, "emulation", lambda strategy, instrument_id: trigger)
    engine, _ = _run(stop_fraction=0.5)
    stops = _stops(engine)
    closes = [o for o in _fills(engine, OrderSide.SELL) if _why(o) == "signal"]
    assert len(closes) >= 5
    assert len(stops) == len(_fills(engine, OrderSide.BUY))
    done = [o for o in stops if o.ts_init < closes[-1].ts_last]
    assert all(o.status == OrderStatus.CANCELED for o in done)
    sold = {o.ts_last for o in _fills(engine, OrderSide.SELL)}
    assert all(o.ts_last in sold for o in done), "a stop outlived its trade"
    held = 1 if engine.cache.positions_open() else 0
    assert len([o for o in stops if not o.is_closed]) == held


def _gapped(drop: float):
    """`walk()` with every candle from FIRST + 6 on scaled by `drop`: one gap down, held."""
    rows = walk()
    at = FIRST + 6
    return [
        (t, o * drop, h * drop, lo * drop, c * drop, v) if i >= at else (t, o, h, lo, c, v)
        for i, (t, o, h, lo, c, v) in enumerate(rows)
    ], (rows[at][0] + STEP) * 1_000_000_000


def test_a_gap_through_the_stop_sells_on_that_candle():
    """A candle opening 30% under the entry fills the 5% stop at or below its trigger, by that
    candle's close. Control: with no stop the same trade is still held then, and NFI closes it
    later by its own signal."""
    rows, gap_close = _gapped(0.7)
    engine, _ = _run(rows=rows, stop_fraction=0.05)
    stop = min(_stops(engine), key=lambda o: o.ts_init)
    assert stop.status == OrderStatus.FILLED
    assert stop.avg_px <= float(stop.trigger_price)
    assert stop.ts_last <= gap_close
    assert _fills(engine, OrderSide.SELL)[0] is stop

    bare, _ = _run(rows=rows)
    first_sale = _fills(bare, OrderSide.SELL)[0]
    assert first_sale.ts_last > gap_close
    assert _why(first_sale) == "signal"
    assert _stops(bare) == []


class Restarted(NfiV2):
    """Forgets the trade a candle after the fill, as a restart does, then adopts it a candle on;
    with `cancel_stop` the stop is gone in between, as a stop lost with the process is."""

    def __init__(self, config, cancel_stop: bool) -> None:
        super().__init__(config)
        self.cancel_stop = cancel_stop
        self.before = self.after = None

    def on_bar(self, bar) -> None:
        if self.held.position_id is not None and self.before is None:
            self.before, self.held = self.held, Held()
            if self.cancel_stop:
                self.cancel_order(self.cache.order(self.before.stop_id))
            return
        if self.before is not None and self.after is None:
            _nfi.adopt(self)
            self.after = self.held
        super().on_bar(bar)


def test_a_restart_adopts_the_trade_and_the_stop_it_already_has():
    """The adopted trade keeps the same working stop and sends no second one, and NFI still
    closes it by its signal, which takes the stop with it."""
    engine, rule = _run(cls=lambda c: Restarted(c, cancel_stop=False), stop_fraction=0.5)
    assert rule.after.position_id == rule.before.position_id
    assert rule.after.stop_id == rule.before.stop_id
    assert rule.after.entry == rule.before.entry
    stop = engine.cache.order(rule.before.stop_id)
    sale = _fills(engine, OrderSide.SELL)[0]
    assert _why(sale) == "signal"
    assert [o for o in _stops(engine) if o.ts_init < sale.ts_last] == [stop]
    assert stop.status == OrderStatus.CANCELED


def test_a_restart_that_finds_no_stop_places_one_at_the_same_price():
    """A trade adopted bare gets a new stop at once, at its entry times (1 - fraction).
    Control: the restart above, with its stop still working, sends none."""
    engine, rule = _run(cls=lambda c: Restarted(c, cancel_stop=True), stop_fraction=0.5)
    old = engine.cache.order(rule.before.stop_id)
    new = engine.cache.order(rule.after.stop_id)
    assert old.status == OrderStatus.CANCELED
    assert new is not None
    assert new.client_order_id != old.client_order_id
    assert new.trigger_price == old.trigger_price
    assert new.ts_init < _fills(engine, OrderSide.SELL)[0].ts_last


class Guarded(NfiV2):
    """Records, on each candle a trade is held after its first close failed, whether its stop
    was working."""

    def __init__(self, config) -> None:
        super().__init__(config)
        self.failed = 0
        self.guarded: list[bool] = []

    def on_bar(self, bar) -> None:
        position = _nfi._open(self)
        if self.failed and position is not None:
            stop = self.cache.order(self.held.stop_id) if self.held.stop_id else None
            self.guarded.append(stop is not None and not stop.is_closed)
        super().on_bar(bar)

    def decide(self, close: float) -> None:
        """Silent while the failed trade is held, so only the retry can close it."""
        if not (self.failed and _nfi._open(self) is not None):
            super().decide(close)


def test_a_close_that_fails_keeps_the_stop_and_is_sent_again(monkeypatch):
    """The first close cannot be sent; the trade keeps the stop it had, and the same exit goes
    again on the next candle with the rule's own decision silenced. Control: the closes that
    follow are production's and fill."""
    real = _nfi.close
    rules: list[Guarded] = []

    def failing(strategy, position, tags=None):
        if not strategy.failed:
            strategy.failed = strategy.clock.timestamp_ns()
            return False
        return real(strategy, position, tags=tags)

    monkeypatch.setattr(_nfi, "close", failing)

    def build(config):
        rules.append(Guarded(config))
        return rules[-1]

    engine, rule = _run(cls=build, stop_fraction=0.5)
    assert rule.failed
    assert rule.guarded
    assert all(rule.guarded)
    sale = _fills(engine, OrderSide.SELL)[0]
    assert _why(sale) == "signal"
    assert sale.order_type == OrderType.MARKET
    assert sale.ts_last == rule.failed + STEP * 1_000_000_000
    assert len([o for o in _stops(engine) if o.ts_init < sale.ts_last]) == 1


class _Asker(Strategy):
    """Publishes the basket's close request for every open position on candle `at`."""

    def __init__(self, bar_type, at: int) -> None:
        super().__init__(StrategyConfig(strategy_id="Asker-1"))
        self.bar_type, self.at, self.seen = bar_type, at, 0

    def on_start(self) -> None:
        self.subscribe_bars(self.bar_type)

    def on_bar(self, bar) -> None:
        self.seen += 1
        if self.seen != self.at:
            return
        for position in self.cache.positions_open():
            topics.publish(self, topics.COMMANDS, {
                "shape": "basket.close", "gate": "basket", "why": "the open book is down",
                "position_id": str(position.id),
            })  # fmt: skip


def _swept(ask: bool):
    from nautilus_trader.model.data import BarType

    bar_type = BarType.from_str("BTCUSDT.BINANCE-5-MINUTE-LAST-EXTERNAL")
    sweeper = Sweeper(SweeperConfig(order_id_tag="BOOK", orphans=False, cooldown_minutes=0))
    extra = (sweeper, _Asker(bar_type, FIRST + 10)) if ask else (sweeper,)
    return _run(stop_fraction=0.5, extra=extra)


def test_a_close_by_the_book_is_counted_as_one_and_takes_the_stop_with_it():
    """Before, NFI read the sweeper's close as its own stop: `stopped` rose and the signal
    said "stop hit". The control run has no request and no such close."""
    engine, rule = _swept(ask=True)
    assert rule.counts["closed_by_book"] == 1
    swept = [o for o in engine.cache.orders() if str(o.strategy_id) == "Sweeper-BOOK"]
    assert [o.status for o in swept] == [OrderStatus.FILLED]
    stopped_at = swept[0].ts_last
    assert all(o.is_closed for o in _stops(engine) if o.ts_init < stopped_at)
    stale = "closed by book: stale: NfiV6-CAP is not running"
    assert _nfi.exit_reason(stale) == "closed by the book (desk retired)"

    _, plain = _swept(ask=False)
    assert plain.counts["closed_by_book"] == 0
    assert rule.counts["stopped"] == plain.counts["stopped"]


class _Order:
    def __init__(self, oid, strategy_id) -> None:
        self.client_order_id, self.strategy_id, self.tags = oid, strategy_id, []
        self.order_type, self.side = OrderType.MARKET, OrderSide.SELL


class _Cache:
    def __init__(self, *orders) -> None:
        self.held = {o.client_order_id: o for o in orders}

    def order(self, oid):
        return self.held.get(oid)

    def orders(self, **_):
        return []


class _Desk:
    """What `_nfi.closed` reads of a desk: its held trade, cache, counts and instrument."""

    def __init__(self, cache, stop_id=None) -> None:
        from nautilus_trader.test_kit.providers import TestInstrumentProvider

        self.id = "NfiV6-1"
        from types import SimpleNamespace

        self.instrument = TestInstrumentProvider.btcusdt_binance()
        self.config = SimpleNamespace(instrument_id=self.instrument.id)
        self.cache = cache
        self.held = Held(position_id="P-1", entry=100.0, stop_id=stop_id)
        self.counts = dict.fromkeys(_nfi.COUNTS, 0)
        self.log = type("Log", (), {"info": lambda *_: None})()


def _close(desk, closing_order_id, monkeypatch) -> str:
    from types import SimpleNamespace

    posted = []
    monkeypatch.setattr(_nfi.sig, "publish", lambda _s, payload: posted.append(payload))
    event = SimpleNamespace(
        position_id="P-1", closing_order_id=closing_order_id, avg_px_open=100.0, avg_px_close=99.0
    )
    _nfi.closed(desk, event, "nfi_v6")
    (payload,) = posted
    return payload["signal"]["setup"]


def test_a_close_that_no_stop_made_never_reads_stop_hit(monkeypatch):
    """CAP/USDT on 2026-12-27 posted "stop hit" for a desk with no stop: any close the rule did
    not send fell through to "stop". Its own stop order is the control, and still reads so."""
    stray = _Order("O-OWN-CLOSE", "NfiV6-1")
    desk = _Desk(_Cache(stray), stop_id="O-STOP")
    assert _close(desk, "O-OWN-CLOSE", monkeypatch) == "5m · closed outside the rule"
    assert desk.counts["stopped"] == 0
    assert desk.counts["closed_outside"] == 1

    unknown = _Desk(_Cache())
    assert _close(unknown, "O-GONE", monkeypatch) == "5m · closed outside the rule"

    stopped = _Desk(_Cache(), stop_id="O-STOP")
    assert _close(stopped, "O-STOP", monkeypatch) == "5m · stop hit"
    assert stopped.counts["stopped"] == 1


def test_the_public_alert_carries_only_fixed_words_for_a_close_it_did_not_make():
    """The channel is public: a book reason or an order id in the free text would publish how
    the desk manages its book. A known prefix maps to fixed words; anything else is dropped."""
    secret = "closed by book: net -2.3 sigma on 7 positions, NfiV6-CAP"
    assert _nfi.exit_reason(secret) == "closed by the book"
    asked = "closed by book: asked by the basket: net -2.3 sigma"
    assert _nfi.exit_reason(asked) == "closed by the book (book-level exit)"
    outside = "closed outside the rule (market sell of NfiV6-CAPUSDT_SPOT_NV6_5m_BYBIT)"
    assert _nfi.exit_reason(outside) == "closed outside the rule"
