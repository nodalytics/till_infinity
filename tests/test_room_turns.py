"""`room`'s bounce, loud, no-limit and BTC-turn break-even behaviours, each against a control.

Each test names the behaviour it protects and pairs it with a control the same
path lets through, so a change that fires on every trade, or on none, fails.
"""

from __future__ import annotations

import pytest
from _room_kit import BTC, H_NS, T0, GaugeReplay, GaugeReplayConfig, bars, calm, engine, quiet_base
from nautilus_trader.model.enums import OrderSide, OrderStatus, OrderType
from test_room_orders import OTHER, ZKP, Probe, orders, path, ramp
from test_room_orders import run as run_one

from till_infinity.risk.room import actors
from till_infinity.strategies.room._calls import Call, ceil_to
from till_infinity.strategies.room.room import Room, RoomConfig, is_loud

UP = {"d30": 0.05, "d7": 0.01}
DOWN = {"d30": -0.05, "d7": -0.01}
BOUNCE = {"d30": -0.02, "d7": 0.06}


def scan_rows(loud: bool) -> list[tuple[float, ...]]:
    """A rule A breakout; `loud` puts a busy day before the burst so only `volx` misses."""
    if not loud:
        return quiet_base() + [(1.055, 1.06, 1.05, 1.055, 20_000.0)] * 3
    rows = quiet_base(burst=6.0)
    for k in range(880, 900):
        o, h, low, c, _ = rows[k]
        rows[k] = (o, h, low, c, 1.5 * 20_000.0)
    return rows + [(1.055, 1.06, 1.05, 1.055, 20_000.0)] * 3


def scan(rows, btc=UP, **cfg):
    e = engine([BTC, ZKP], usdt=100_000.0)
    b, q = bars(ZKP, rows)
    e.add_data(b)
    e.add_data(q)
    gauges = calm(["ZKPUSDT"], **{actors.BTC: btc})
    e.add_actor(GaugeReplay(GaugeReplayConfig(every_hour=gauges, hours=len(rows))))
    room = Room(
        RoomConfig(
            instrument_id=BTC.id, host_gauges=False, manage_step="1-HOUR", sell_haircut=0.0,
            track=("ZKPUSDT",), **{"capital": 500.0, **cfg},
        )
    )  # fmt: skip
    e.add_strategy(room)
    e.run()
    return e, room


def trade_of(room):
    return next(iter([*room.calls.trades.values(), *room.calls.closed]))


def bought(e) -> float:
    return sum(float(o.quantity) * float(o.price) for o in orders(e, OrderSide.BUY))


class TestBounce:
    def test_a_hard_bounce_buys_at_full_size_marked_bounce(self) -> None:
        _, room = scan(scan_rows(False), btc=BOUNCE)
        trade = trade_of(room)
        assert trade.source == "scanner A bounce"
        assert trade.size == 1.0

    def test_the_control_with_btc_up_is_not_marked(self) -> None:
        _, room = scan(scan_rows(False), btc=UP)
        assert trade_of(room).source == "scanner A"

    def test_a_set_bounce_size_still_cuts_the_size(self) -> None:
        _, room = scan(scan_rows(False), btc=BOUNCE, bounce_size=0.33)
        trade = trade_of(room)
        assert (trade.source, trade.size) == ("scanner A bounce", 0.33)


class TestLoud:
    """Rule A wakes on volume, so a quiet last day is the check it most often fails."""

    def test_rule_a_missing_only_volx_is_taken_at_a_tenth_marked_loud(self) -> None:
        e, room = scan(scan_rows(True), capital=5_000.0)
        (signal,) = room.signals
        assert signal["off"] == ["volx"]
        assert signal["taken"]
        assert signal["loud"]
        trade = trade_of(room)
        assert (trade.source, trade.size) == ("scanner A loud", 0.1)
        normal_e, normal = scan(scan_rows(False), capital=5_000.0)
        assert trade_of(normal).size == 1.0
        assert bought(e) / bought(normal_e) == pytest.approx(0.1, rel=0.05)

    def test_the_control_with_loud_off_records_the_miss_and_buys_nothing(self) -> None:
        e, room = scan(scan_rows(True), capital=5_000.0, loud_size=0.0)
        (signal,) = room.signals
        assert signal["off"] == ["volx"]
        assert not signal["taken"]
        assert not orders(e, OrderSide.BUY)

    def test_only_rule_a_with_volx_its_only_miss_is_loud(self) -> None:
        assert is_loud("A", ["volx"], 0.1)
        assert not is_loud("A2", ["volx"], 0.1)
        assert not is_loud("A", ["volx", "mood"], 0.1)
        assert not is_loud("A", [], 0.1), "a passing signal is a normal one"
        assert not is_loud("A", ["volx"], 0.0)


class TestNoLimit:
    def test_zero_open_calls_is_no_limit_and_one_is_one(self) -> None:
        _, free = run_one([1.0] * 4, probe=Second, max_open=0)
        assert (free.why, free.second) == ("", "")
        _, capped = run_one([1.0] * 4, probe=Second, max_open=1)
        assert (capped.why, capped.second) == ("", "1 calls already live")

    def test_zero_scanner_calls_is_no_limit(self) -> None:
        _, room = scan(scan_rows(False), scanner_max_open=0)
        (signal,) = room.signals
        assert signal["taken"]
        assert not signal["full"]


class Second(Probe):
    """`room` with a second call, on another coin, the bar after the first."""

    second = None

    def on_bar(self, bar) -> None:
        super().on_bar(bar)
        if bar.bar_type.instrument_id == ZKP.id and self.seen == self.at + 1:
            self.second = self.calls.place(Call(OTHER.id, 0.9, 0.93, 0.15, "scanner A"), 0.93)


# ---- BTC protect: the filter turning from on to off ----

#: The hour, counted in bars from the first, after which BTC reads down.
OFF_AT = 7


def schedule(off_at: int | None, hours: int) -> dict:
    out = {}
    for k in range(hours + 1):
        at = (T0 + (k + 1) * H_NS) // 1_000_000
        down = off_at is not None and k + 1 >= off_at
        out[at] = calm(["ZKPUSDT"], **{actors.BTC: DOWN if down else UP})
    return out


def run(prices, *, off_at=OFF_AT, probe=None, restart_at=None, **cfg):
    e = engine([BTC, ZKP, OTHER])
    b, q = bars(ZKP, path(prices))
    e.add_data(b)
    e.add_data(q)
    replay = GaugeReplayConfig(schedule=schedule(off_at, len(prices)), hours=len(prices))
    e.add_actor(GaugeReplay(replay))
    p = (probe or Turned)(
        RoomConfig(
            instrument_id=BTC.id, host_gauges=False, manage_step="1-HOUR", sell_haircut=0.0,
            track=("ZKPUSDT",), **{"capital": 500.0, **cfg},
        ),
        2,
    )  # fmt: skip
    p.restart_at = restart_at
    e.add_strategy(p)
    e.run()
    return e, p


#: The break-even on a BTC turn, which is off unless set.
ON = {"btc_turn_breakeven": True}


@pytest.fixture(autouse=True)
def _unset(monkeypatch) -> None:
    monkeypatch.delenv("TRADING_ROOM_BTC_TURN_BREAKEVEN", raising=False)


#: Up 5% by the turn, under the +10% partial and the +15% trail.
RISE = [1.0] * 3 + ramp(1.0, 1.05, 3) + [1.05] * 4


class TestBreakEven:
    """With `btc_turn_breakeven` on, as room traded until the break-even was dropped."""

    def test_a_winner_gets_its_stop_at_the_average_buy_plus_fees_when_btc_turns(self) -> None:
        e, p = run(RISE, **ON)
        trade = trade_of(p)
        assert trade.break_even
        assert trade.stop == ceil_to(trade.entry * 1.003, 1e-5)
        (stop,) = [o for o in orders(e, OrderSide.SELL, OrderType.STOP_MARKET) if not o.is_closed]
        assert float(stop.trigger_price) == pytest.approx(trade.stop)

    def test_the_control_with_btc_staying_up_keeps_the_first_stop(self) -> None:
        _, p = run(RISE, off_at=None, **ON)
        trade = trade_of(p)
        assert not trade.break_even
        assert trade.stop == trade.first_stop

    def test_the_control_at_a_loss_keeps_its_stop_and_is_not_sold(self) -> None:
        _, p = run([1.0] * 3 + ramp(1.0, 0.985, 3) + [0.985] * 4, **ON)
        assert not p.calls.closed
        trade = trade_of(p)
        assert trade.status == "open"
        assert not trade.break_even
        assert trade.stop == trade.first_stop

    def test_unfilled_buys_are_cancelled_first(self) -> None:
        e, _ = run(RISE, **ON)
        (top, mid) = sorted(orders(e, OrderSide.BUY), key=lambda o: -float(o.price))
        assert top.status == OrderStatus.FILLED
        assert mid.status == OrderStatus.CANCELED

    def test_the_control_without_the_turn_leaves_the_lower_buy_waiting(self) -> None:
        e, _ = run(RISE, off_at=None, **ON)
        (_, mid) = sorted(orders(e, OrderSide.BUY), key=lambda o: -float(o.price))
        assert mid.is_open

    def test_a_fall_through_the_raised_stop_closes_as_a_break_even_stop(self) -> None:
        _, p = run([*RISE, *ramp(1.05, 0.99, 12)], **ON)
        trade = p.calls.closed[-1]
        assert trade.reason == "BREAK-EVEN STOP"
        assert trade.pnl == pytest.approx(0.0, abs=0.3)

    def test_the_control_without_the_turn_holds_through_the_same_fall(self) -> None:
        _, p = run([*RISE, *ramp(1.05, 0.99, 12)], off_at=None, **ON)
        assert not p.calls.closed
        assert trade_of(p).status == "open"

    def test_it_happens_once_per_turn_and_not_while_btc_stays_down(self) -> None:
        """A trade raised at the turn and lowered by hand stays lowered until the next turn."""
        _, p = run([*RISE, 1.05, 1.05], probe=Lowered, **ON)
        trade = trade_of(p)
        assert trade.stop == trade.first_stop
        assert p.calls.market_on is False

    def test_the_last_reading_survives_a_restart_so_the_turn_is_seen(self) -> None:
        """Restarted on the hour BTC turns, the saved `on` still sees on-to-off."""
        _, p = run(RISE, restart_at=OFF_AT, **ON)
        assert trade_of(p).break_even
        _, forgot = run(RISE, restart_at=OFF_AT, probe=Amnesiac, **ON)
        assert not trade_of(forgot).break_even, "a first reading after no record is not a turn"


class TestBreakEvenOff:
    """The default: a BTC turn moves no stop, and each long it would have moved is counted."""

    def test_a_turn_leaves_the_stop_and_the_lower_buy_where_they_were(self) -> None:
        e, p = run(RISE)
        trade = trade_of(p)
        assert (trade.break_even, trade.to_break_even) == (False, False)
        assert trade.stop == trade.first_stop
        (_, mid) = sorted(orders(e, OrderSide.BUY), key=lambda o: -float(o.price))
        assert mid.is_open
        assert p.counts == {"btc_turn_kept": 1}
        assert p.calls.market_on is False

    def test_the_control_without_a_turn_counts_nothing(self) -> None:
        _, p = run(RISE, off_at=None)
        assert p.counts == {}

    def test_the_control_at_a_loss_counts_nothing(self) -> None:
        """Only a long the break-even would have moved is counted, not every open one."""
        _, p = run([1.0] * 3 + ramp(1.0, 0.985, 3) + [0.985] * 4)
        assert p.counts == {}

    def test_a_fall_after_the_turn_holds_as_it_would_with_no_turn(self) -> None:
        _, p = run([*RISE, *ramp(1.05, 0.99, 12)])
        assert not p.calls.closed
        assert trade_of(p).status == "open"

    def test_the_partial_still_sells_half_after_a_turn(self) -> None:
        """The other exits are untouched: +12% after the turn sells half as it would unturned."""
        prices = [*RISE, *ramp(1.05, 1.12, 3), 1.12]
        _, p = run(prices)
        _, unturned = run(prices, off_at=None)
        assert trade_of(p).partial_done
        assert trade_of(unturned).partial_done
        assert trade_of(p).stop == trade_of(unturned).stop

    def test_the_environment_turns_it_on(self, monkeypatch) -> None:
        monkeypatch.setenv("TRADING_ROOM_BTC_TURN_BREAKEVEN", "1")
        _, p = run(RISE)
        assert trade_of(p).break_even
        assert p.counts == {}


class Turned(Probe):
    """`room` with one call, its calls rebuilt from the saved record on bar `restart_at`."""

    restart_at = None
    forget = False

    def on_bar(self, bar) -> None:
        super().on_bar(bar)
        if bar.bar_type.instrument_id != ZKP.id or self.seen != self.restart_at:
            return
        saved = self.cache.get(self._key("calls"))
        self.calls.trades.clear()
        self.calls.market_on = None
        if self.forget:
            import json

            kept = json.loads(saved)
            kept.pop("market_on")
            saved = json.dumps(kept).encode()
        self.calls.restore(saved)


class Amnesiac(Turned):
    forget = True


class Lowered(Turned):
    """Puts the stop back down two hours after the turn, while BTC still reads down."""

    def on_bar(self, bar) -> None:
        super().on_bar(bar)
        if bar.bar_type.instrument_id == ZKP.id and self.seen == OFF_AT + 2:
            trade = trade_of(self)
            if trade.break_even:
                trade.stop = trade.first_stop
