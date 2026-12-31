"""room's shorts in an engine: sold in legs at the trade's leverage, protected above and
below, and closed by the stop on a rally or the target on a fall - each beside its control."""

from __future__ import annotations

from decimal import Decimal

from _room_kit import GaugeReplay, GaugeReplayConfig, bars, calm, coin
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.enums import AccountType, OmsType, OrderSide, OrderType
from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Currency, Money, Price, Quantity

from till_infinity.risk.room.market import Contract
from till_infinity.strategies.room._calls import Call
from till_infinity.strategies.room._perps import short_zone
from till_infinity.strategies.room.room import Room, RoomConfig


def perp(symbol: str) -> CryptoPerpetual:
    base = symbol.removesuffix("USDT")
    return CryptoPerpetual(
        instrument_id=InstrumentId(Symbol(f"{symbol}-LINEAR"), Venue("BYBIT")),
        raw_symbol=Symbol(symbol),
        base_currency=Currency.from_str(base),
        quote_currency=USDT,
        settlement_currency=USDT,
        is_inverse=False,
        price_precision=5,
        size_precision=1,
        price_increment=Price(1e-05, precision=5),
        size_increment=Quantity(0.1, precision=1),
        max_quantity=Quantity(9_000_000, precision=1),
        min_quantity=Quantity(0.1, precision=1),
        max_notional=None,
        min_notional=Money(5.0, USDT),
        max_price=Price(1000, precision=5),
        min_price=Price(1e-05, precision=5),
        margin_init=Decimal("0.1"),
        margin_maint=Decimal("0.005"),
        maker_fee=Decimal("0.0002"),
        taker_fee=Decimal("0.00055"),
        ts_event=0,
        ts_init=0,
    )


ZKP = perp("ZKPUSDT")
CONTRACT = Contract("ZKPUSDT", "ZKP", "USDT", True, 2e6, 0.0, 25.0)


class ShortProbe(Room):
    """`room` with one short placed on the close of the perp's bar `at`; `tripped` is set on
    the switch at start, as a restart would restore it."""

    def __init__(
        self, config: RoomConfig, at: int, leverage: int = 2, tripped: str = "", turn: int = 0
    ):
        super().__init__(config)
        self.at, self.seen, self.why, self.lev, self.tripped = at, 0, None, leverage, tripped
        #: The bar on which BTC turns against the shorts; 0 never.
        self.turn = turn

    def on_start(self) -> None:
        super().on_start()
        if self.tripped:
            self.shorts.switch.tripped[self.tripped] = "set by the test"
        self.subscribe_bars(self._hourly(ZKP.id))

    def on_bar(self, bar) -> None:
        super().on_bar(bar)
        if bar.bar_type.instrument_id != ZKP.id:
            return
        self.seen += 1
        if self.turn and self.seen == self.turn - 1:
            self.shorts.market_turn(True)
        if self.turn and self.seen == self.turn:
            self.shorts.market_turn(False)
        if self.seen == self.at:
            px = float(bar.close)
            lo, hi = short_zone(px)
            call = Call(ZKP.id, lo, hi, 0.15, "scanner A2-fail", 0.5)
            self.why = self.shorts.place(call, px, CONTRACT, self.lev)


def path(prices: list[float]) -> list[tuple[float, ...]]:
    rows, prev = [], prices[0]
    for px in prices:
        rows.append((prev, max(prev, px) * 1.001, min(prev, px) * 0.999, px, 20_000.0))
        prev = px
    return rows


def run(prices: list[float], tripped: str = "", turn: int = 0, **cfg):
    e = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    e.add_venue(
        venue=Venue("BYBIT"),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=None,
        starting_balances=[Money(10_000.0, USDT)],
    )
    anchor = coin("BTCUSDT", "BYBIT")
    for i in (anchor, perp("BTCUSDT"), ZKP):
        e.add_instrument(i)
    b, q = bars(ZKP, path(prices))
    e.add_data(b)
    e.add_data(q)
    e.add_actor(GaugeReplay(GaugeReplayConfig(every_hour=calm([]), hours=len(prices))))
    config = RoomConfig(instrument_id=anchor.id, host_gauges=False, manage_step="1-HOUR", **cfg)
    probe = ShortProbe(config, at=2, tripped=tripped, turn=turn)
    e.add_strategy(probe)
    e.run()
    return e, probe


def orders(e, side, kind=None):
    return [
        o
        for o in e.cache.orders(instrument_id=ZKP.id)
        if o.side == side and (kind is None or o.order_type == kind)
    ]


def ramp(start: float, end: float, hours: int) -> list[float]:
    return [start + (end - start) * (k + 1) / hours for k in range(hours)]


def test_a_short_sells_two_legs_tagged_with_its_leverage_at_half_risk():
    """60% at the signal's close and 40% mid-zone above it, each carrying `leverage=2`, and
    the call risks about half of room's 1.02% of the short book's capital."""
    e, p = run([1.0] * 6)
    assert p.why == ""
    sells = orders(e, OrderSide.SELL, OrderType.LIMIT)
    assert [float(o.price) for o in sells] == [1.0, 1.018]
    assert all("leverage=2" in o.tags for o in sells)
    (trade,) = p.shorts.trades.values()
    half = 0.0102 * p.config.short_capital * 0.5
    assert 0.8 * half < trade.risk <= half * 1.01


def test_a_filled_short_is_protected_by_a_stop_above_and_a_target_below():
    e, _ = run([1.0] * 6)
    buys = orders(e, OrderSide.BUY)
    stop = [o for o in buys if o.order_type == OrderType.STOP_MARKET and o.is_open]
    target = [o for o in buys if o.order_type == OrderType.LIMIT and o.is_open]
    assert len(stop) == 1
    assert len(target) == 1
    assert all(o.is_reduce_only for o in stop + target)
    assert float(stop[0].trigger_price) > 1.036
    assert float(target[0].price) < 1.0


def test_a_rally_stops_the_short_out_and_a_fall_takes_the_target():
    """Up 20% closes it at the stop for a loss the switch counts; down 20%, the control,
    closes it at the target for a gain."""
    _, up = run([1.0] * 3 + ramp(1.0, 1.2, 10))
    _, down = run([1.0] * 3 + ramp(1.0, 0.8, 10))
    (lost,) = up.shorts.closed
    (won,) = down.shorts.closed
    assert lost.reason == "STOP"
    assert lost.pnl < 0
    assert won.reason.startswith("TARGET")
    assert won.pnl > 0
    assert up.shorts.switch.run == 1
    assert down.shorts.switch.run == 0


def test_a_tripped_switch_sells_nothing():
    """The switch's reason is the refusal and no order leaves; untripped, the first test's
    control, the same bar sells."""
    e, p = run([1.0] * 6, tripped="losers")
    assert p.why.startswith("halted: losers")
    assert not orders(e, OrderSide.SELL)


def test_btc_turning_moves_a_short_in_profit_to_break_even():
    """Down 6% then BTC turns: the stop moves to the average sell less 0.3%, so the rally
    after closes it near flat, the fill a quote past the trigger. With no turn - the
    control - the same rally takes the full stop."""
    prices = [1.0] * 3 + ramp(1.0, 0.94, 4) + ramp(0.94, 1.2, 12)
    _, turned = run(prices, turn=8)
    _, control = run(prices)
    (saved,) = turned.shorts.closed
    (lost,) = control.shorts.closed
    assert saved.reason == "BREAK-EVEN STOP"
    assert saved.pnl / saved.risk > -0.1
    assert lost.reason == "STOP"
    assert lost.pnl / lost.risk < -0.5


def test_open_risk_over_its_cap_refuses_a_short():
    """At a cap of 0.1% of capital a 0.5% call is refused by its risk, not by a count; the
    first test, at the default 15%, is the control that sells."""
    e, p = run([1.0] * 6, short_max_risk=0.001)
    assert p.why.startswith("open risk")
    assert not orders(e, OrderSide.SELL)


class PerpLongProbe(ShortProbe):
    """`room` with one perp long placed on the close of the perp's bar `at`."""

    def on_bar(self, bar) -> None:
        Room.on_bar(self, bar)
        if bar.bar_type.instrument_id != ZKP.id:
            return
        self.seen += 1
        if self.seen == self.at:
            px = float(bar.close)
            call = Call(ZKP.id, px / 1.036, px, 0.15, "scanner A", 1.0)
            self.why = self.perp_longs.place(call, px, CONTRACT, self.lev)


def run_long(prices: list[float], off_at: int | None, **cfg):
    """A perp long, with BTC's filter turning off on the hour closing bar `off_at`."""
    from _room_kit import H_NS, T0

    from till_infinity.risk.room import actors

    hours = len(prices)
    down = {"d30": -0.05, "d7": -0.01}
    schedule = {
        (T0 + (k + 1) * H_NS) // 1_000_000: calm(
            [], **({actors.BTC: down} if off_at is not None and k + 1 >= off_at else {})
        )
        for k in range(hours + 1)
    }
    e = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    e.add_venue(
        venue=Venue("BYBIT"),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=None,
        starting_balances=[Money(10_000.0, USDT)],
    )
    anchor = coin("BTCUSDT", "BYBIT")
    for i in (anchor, perp("BTCUSDT"), ZKP):
        e.add_instrument(i)
    b, q = bars(ZKP, path(prices))
    e.add_data(b)
    e.add_data(q)
    e.add_actor(GaugeReplay(GaugeReplayConfig(schedule=schedule, hours=hours)))
    config = RoomConfig(instrument_id=anchor.id, host_gauges=False, manage_step="1-HOUR", **cfg)
    probe = PerpLongProbe(config, at=2)
    e.add_strategy(probe)
    e.run()
    return e, probe


#: Up 5% on the perp by the turn on bar 7.
LONG_RISE = [1.0] * 3 + ramp(1.0, 1.05, 3) + [1.05] * 4


def test_a_btc_turn_keeps_a_perp_longs_stop_and_counts_it(monkeypatch):
    """Off by default: the perp long's stop stays where it was placed and the turn is counted;
    with `btc_turn_breakeven` on, the control, the same turn moves it to break-even."""
    monkeypatch.delenv("TRADING_ROOM_BTC_TURN_BREAKEVEN", raising=False)
    _, kept = run_long(LONG_RISE, off_at=7)
    _, moved = run_long(LONG_RISE, off_at=7, btc_turn_breakeven=True)
    (k,) = kept.perp_longs.trades.values()
    (m,) = moved.perp_longs.trades.values()
    assert kept.why == moved.why == ""
    assert (k.break_even, kept.counts) == (False, {"btc_turn_kept": 1})
    assert (m.break_even, moved.counts) == (True, {})
    assert m.stop > k.stop


def test_a_short_kill_switch_trip_reaches_the_dm(monkeypatch):
    """A trip used to reach only the log; it now says the book, the reading and the reset.
    The control: the falling path, a win, trips nothing and says nothing."""
    from till_infinity.strategies import _signal as sig

    sent: list[dict] = []
    real = sig.publish
    monkeypatch.setattr(sig, "publish", lambda s, p: (sent.append(p), real(s, p))[1])
    run([1.0] * 3 + ramp(1.0, 1.2, 10), short_losers=1)
    trips = [p for p in sent if "kill switch" in p["title"]]
    assert [p["title"] for p in trips] == ["🛑 Bybit shorts kill switch: 1 losers in a row"]
    assert trips[0]["fields"]["shape"] == "trade"
    assert trips[0]["body"] == "stop entries, resets by hand"
    sent.clear()
    run([1.0] * 3 + ramp(1.0, 0.8, 10), short_losers=1)
    assert not [p for p in sent if "kill switch" in p["title"]]
