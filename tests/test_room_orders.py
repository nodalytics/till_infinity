"""`room`'s calls in an engine: the legs, the exits and the halt, on hourly bars with quotes.

A call is planted on a chosen bar and the path after it decides what must
happen. Each exit has a path that reaches it and a control that stops short,
so an exit firing on every trade would fail here.
"""

from __future__ import annotations

from typing import ClassVar

import pytest
from _room_kit import (
    BTC,
    GaugeReplay,
    GaugeReplayConfig,
    bars,
    calm,
    coin,
    engine,
    quiet_base,
)
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.enums import OrderSide, OrderStatus, OrderType, TimeInForce
from nautilus_trader.trading.strategy import Strategy

from till_infinity.risk.room import actors
from till_infinity.strategies.room._calls import Call
from till_infinity.strategies.room.room import Room, RoomConfig

ZKP = coin("ZKPUSDT")
OTHER = coin("DIAUSDT")


class Probe(Room):
    """`room` with one call placed on the close of bar `at`, zone `lo..hi` as fractions of it."""

    def __init__(
        self, config: RoomConfig, at: int, lo: float = 1 / 1.036, hi: float = 1.0, target=0.15
    ):
        super().__init__(config)
        self.at, self.lo, self.hi, self.seen, self.why = at, lo, hi, 0, None
        self.target = target

    def on_bar(self, bar) -> None:
        super().on_bar(bar)
        if bar.bar_type.instrument_id != ZKP.id:
            return
        self.seen += 1
        if self.seen == self.at:
            px = float(bar.close)
            call = Call(ZKP.id, px * self.lo, px * self.hi, self.target, "scanner A")
            self.why = self.calls.place(call, px)


def path(prices: list[float]) -> list[tuple[float, ...]]:
    rows, prev = [], prices[0]
    for px in prices:
        rows.append((prev, max(prev, px) * 1.001, min(prev, px) * 0.999, px, 20_000.0))
        prev = px
    return rows


def run(prices, *, at: int = 2, extra=(), probe_kw=None, **cfg):
    e = engine([BTC, ZKP, OTHER])
    b, q = bars(ZKP, path(prices))
    e.add_data(b)
    e.add_data(q)
    for strategy in extra:
        e.add_strategy(strategy)
    e.add_actor(GaugeReplay(GaugeReplayConfig(every_hour=calm(["ZKPUSDT"]), hours=len(prices))))
    probe = Probe(
        RoomConfig(
            instrument_id=BTC.id,
            host_gauges=False,
            manage_step="1-HOUR",
            sell_haircut=0.0,
            track=("ZKPUSDT",),
            **cfg,
        ),
        at,
        **(probe_kw or {}),
    )
    e.add_strategy(probe)
    e.run()
    return e, probe


def orders(e, side, kind=None, status=None):
    return [
        o
        for o in e.cache.orders(instrument_id=ZKP.id)
        if o.side == side
        and (kind is None or o.order_type == kind)
        and (status is None or o.status == status)
    ]


def ramp(start: float, end: float, hours: int) -> list[float]:
    return [start + (end - start) * (k + 1) / hours for k in range(hours)]


class TestEntry:
    def test_two_legs_sixty_at_the_top_forty_mid_zone_sized_to_lose_ten(self) -> None:
        e, p = run([1.0] * 6)
        buys = orders(e, OrderSide.BUY, OrderType.LIMIT)
        assert p.why == ""
        assert [float(o.price) for o in buys] == [1.0, 0.98263]
        top, mid = (float(o.quantity) for o in buys)
        assert top / (top + mid) == pytest.approx(0.6, abs=0.01)
        (trade,) = p.calls.trades.values()
        assert trade.risk == pytest.approx(10.0, rel=0.01)

    def test_a_small_budget_is_cut_by_the_notional_cap(self) -> None:
        """At 200 of capital a quarter is 50, under the ~95 the 10 loss would buy."""
        e, _ = run([1.0] * 6, capital=200.0)
        notional = sum(
            float(o.quantity) * float(o.price) for o in orders(e, OrderSide.BUY, OrderType.LIMIT)
        )
        assert notional == pytest.approx(50.0, rel=0.01)

    def test_the_control_buys_more_with_the_default_budget(self) -> None:
        e, _ = run([1.0] * 6)
        notional = sum(
            float(o.quantity) * float(o.price) for o in orders(e, OrderSide.BUY, OrderType.LIMIT)
        )
        assert notional > 80.0

    def test_the_rule_never_sells_what_it_does_not_hold(self) -> None:
        """Long only: every sell it sends reduces a holding it bought."""
        e, _ = run([1.0] * 3 + ramp(1.0, 1.2, 20))
        sells = orders(e, OrderSide.SELL)
        assert sells
        assert all(o.is_reduce_only for o in sells)
        bought = sum(float(o.filled_qty) for o in orders(e, OrderSide.BUY))
        assert sum(float(o.filled_qty) for o in sells) <= bought


class TestLegExpiry:
    BELOW: ClassVar[dict] = {"lo": 0.90 / 1.036, "hi": 0.90}

    def test_unfilled_legs_are_cancelled_after_24_hours(self) -> None:
        e, p = run([1.0] * 30, probe_kw=self.BELOW)
        buys = orders(e, OrderSide.BUY, OrderType.LIMIT)
        assert buys
        assert all(o.status == OrderStatus.CANCELED for o in buys)
        assert p.calls.closed[-1].status == "expired"

    def test_at_23_hours_they_still_wait(self) -> None:
        e, p = run([1.0] * 24, probe_kw=self.BELOW)
        assert all(o.is_open for o in orders(e, OrderSide.BUY, OrderType.LIMIT))
        assert next(iter(p.calls.trades.values())).status == "waiting"


class TestPartial:
    def test_half_is_sold_once_at_ten_percent(self) -> None:
        """Up 11%, back to 5%, up 11% again: one sale, not two."""
        prices = [1.0] * 3 + ramp(1.0, 1.11, 3) + ramp(1.11, 1.05, 3) + ramp(1.05, 1.11, 3)
        e, p = run(prices, at=2)
        market = orders(e, OrderSide.SELL, OrderType.MARKET, OrderStatus.FILLED)
        assert len(market) == 1
        (trade,) = p.calls.trades.values()
        assert trade.partial_done

    def test_under_ten_percent_nothing_is_sold(self) -> None:
        e, _ = run([1.0] * 3 + ramp(1.0, 1.09, 4) + [1.09] * 3)
        assert not orders(e, OrderSide.SELL, OrderType.MARKET, OrderStatus.FILLED)


#: A target above every path here, so the trail is what moves.
TALL = {"target": 0.6}


def held_stop(p: Probe) -> float:
    (trade,) = p.calls.trades.values()
    return trade.stop


class TestTrailing:
    def test_the_stop_follows_ten_percent_under_the_high_once_up_fifteen(self) -> None:
        # The partial is off so the move is the trail's alone; the target is above the path.
        prices = [1.0] * 3 + ramp(1.0, 1.14, 4)
        _, p = run(prices, partial=0.0, probe_kw=TALL)
        first = held_stop(p)
        _, p2 = run([*prices, 1.145], partial=0.0, probe_kw=TALL)
        assert held_stop(p2) == first, "not armed at +14.5%"
        _, p3 = run([*prices, 1.145, 1.17], partial=0.0, probe_kw=TALL)
        assert held_stop(p3) == pytest.approx(1.17 * 1.001 * 0.9, rel=1e-4)

    def test_armed_the_stop_is_ten_percent_under_the_peak(self) -> None:
        prices = [1.0] * 3 + ramp(1.0, 1.25, 5)
        _, p = run(prices, partial=0.0, probe_kw=TALL)
        (trade,) = p.calls.trades.values()
        assert trade.trailing
        assert trade.stop == pytest.approx(trade.peak * 0.9, rel=1e-4)

    def test_a_new_high_under_the_step_does_not_move_it(self) -> None:
        prices = [1.0] * 3 + ramp(1.0, 1.25, 5)
        _, p = run(prices, partial=0.0, probe_kw=TALL)
        _, q = run([*prices, 1.2505], partial=0.0, probe_kw=TALL)
        assert held_stop(q) == held_stop(p)


class TestTimeStop:
    def test_sold_at_market_after_fourteen_days(self) -> None:
        e, p = run([1.0] * (3 + 14 * 24 + 2))
        assert orders(e, OrderSide.SELL, OrderType.MARKET, OrderStatus.FILLED)
        assert p.calls.closed[-1].reason.startswith("max hold")

    def test_held_on_day_thirteen(self) -> None:
        e, _ = run([1.0] * (3 + 13 * 24))
        assert not orders(e, OrderSide.SELL, OrderType.MARKET)


class Holder(Strategy):
    """Another rule holding DIA on the same account, bought on its first quote."""

    def __init__(self) -> None:
        super().__init__(StrategyConfig(strategy_id="Holder-001"))

    def on_start(self) -> None:
        self.subscribe_quote_ticks(OTHER.id)

    def on_quote_tick(self, tick) -> None:
        if self.cache.positions_open(instrument_id=OTHER.id) or self.cache.orders(
            instrument_id=OTHER.id
        ):
            return
        self.submit_order(
            self.order_factory.market(
                instrument_id=OTHER.id,
                order_side=OrderSide.BUY,
                quantity=OTHER.make_qty(100),
                time_in_force=TimeInForce.GTC,
            )
        )


def run_with_other(prices, **cfg):
    e = engine([BTC, ZKP, OTHER])
    for inst in (ZKP, OTHER):
        b, q = bars(inst, path(prices))
        e.add_data(b)
        e.add_data(q)
    other = Holder()
    e.add_strategy(other)
    e.add_actor(GaugeReplay(GaugeReplayConfig(every_hour=calm(["ZKPUSDT"]), hours=len(prices))))
    probe = Probe(
        RoomConfig(
            instrument_id=BTC.id, host_gauges=False, manage_step="1-HOUR", sell_haircut=0.0,
            track=("ZKPUSDT",), **cfg,
        ),
        2,
    )  # fmt: skip
    e.add_strategy(probe)
    e.run()
    return e, probe


class TestHalt:
    # A 40 loss uncapped on a 500 budget, halting at 5%: an 8% fall, above the stop, is ~30.
    FALL = [1.0] * 3 + ramp(1.0, 0.92, 3) + [0.92] * 3

    def test_the_halt_sells_this_rules_trade_and_leaves_the_other_rules(self) -> None:
        e, p = run_with_other(self.FALL, loss=40.0, max_notional=1.0, drawdown=0.05)
        assert p.calls.halt.halted
        assert not e.cache.positions_open(instrument_id=ZKP.id)
        assert e.cache.positions_open(instrument_id=OTHER.id), "another rule's position"

    def test_the_control_at_a_10pc_halt_holds_through_the_same_fall(self) -> None:
        e, p = run_with_other(self.FALL, loss=40.0, max_notional=1.0, drawdown=0.10)
        assert not p.calls.halt.halted
        assert e.cache.positions_open(instrument_id=ZKP.id)

    def test_a_halted_rule_takes_no_new_call(self) -> None:
        _, p = run_with_other(self.FALL, loss=40.0, max_notional=1.0, drawdown=0.05)
        assert p.calls.place(Call(OTHER.id, 0.9, 0.93, 0.15, "scanner A"), 0.93) == "halted"


def scan(**gauges):
    rows = quiet_base() + [(1.055, 1.06, 1.05, 1.055, 20_000.0)] * 3
    e = engine([BTC, ZKP])
    b, q = bars(ZKP, rows)
    e.add_data(b)
    e.add_data(q)
    e.add_actor(
        GaugeReplay(GaugeReplayConfig(every_hour=calm(["ZKPUSDT"], **gauges), hours=len(rows)))
    )
    room = Room(
        RoomConfig(
            instrument_id=BTC.id, host_gauges=False, manage_step="1-HOUR", sell_haircut=0.0,
            track=("ZKPUSDT",),
        )
    )  # fmt: skip
    e.add_strategy(room)
    e.run()
    return e, room


class TestScan:
    def test_a_quiet_base_breaking_out_is_bought_through_the_scan(self) -> None:
        e, room = scan()
        assert [(s["shape"], s["taken"]) for s in room.signals] == [("A", True)]
        (buy, _) = orders(e, OrderSide.BUY, OrderType.LIMIT)
        assert float(buy.price) == pytest.approx(1.055)

    def test_a_weak_market_shuts_the_scan(self) -> None:
        e, room = scan(**{actors.MOOD: {"mood": 0.3}})
        assert room.signals == []
        assert not orders(e, OrderSide.BUY)

    def test_a_coin_failing_the_taste_is_recorded_and_not_bought(self) -> None:
        """The pool says small; a coin trading 4M a day is not, and is logged as such."""
        _, room = scan()
        assert room.signals[0]["daily"] < 3e6
        e2, room2 = scan_big()
        assert [s["off"] for s in room2.signals] == [["size"]]
        assert not orders(e2, OrderSide.BUY)


def scan_big():
    rows = [(o, h, low, c, v * 5) for o, h, low, c, v in quiet_base()]
    rows += [(1.055, 1.06, 1.05, 1.055, 100_000.0)] * 3
    e = engine([BTC, ZKP])
    b, q = bars(ZKP, rows)
    e.add_data(b)
    e.add_data(q)
    e.add_actor(GaugeReplay(GaugeReplayConfig(every_hour=calm(["ZKPUSDT"]), hours=len(rows))))
    room = Room(
        RoomConfig(
            instrument_id=BTC.id, host_gauges=False, manage_step="1-HOUR", sell_haircut=0.0,
            track=("ZKPUSDT",),
        )
    )  # fmt: skip
    e.add_strategy(room)
    e.run()
    return e, room
