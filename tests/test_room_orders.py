"""`room`'s calls in an engine: the legs, the exits and the halt, on hourly bars with quotes.

A call is planted on a chosen bar and the path after it decides what must
happen. Each exit has a path that reaches it and a control that stops short,
so an exit firing on every trade would fail here.
"""

from __future__ import annotations

import sys
from decimal import Decimal
from types import SimpleNamespace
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
from nautilus_trader.model.data import BarType
from nautilus_trader.model.enums import (
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
    TriggerType,
)
from nautilus_trader.model.objects import Money
from nautilus_trader.trading.strategy import Strategy

from till_infinity.risk import overlap
from till_infinity.risk.room import actors
from till_infinity.strategies import _spot
from till_infinity.strategies._sweep import Sweeper, SweeperConfig
from till_infinity.strategies.room import _calls as room_calls
from till_infinity.strategies.room import room as room_module
from till_infinity.strategies.room._calls import SALE_RETRIES, Call
from till_infinity.strategies.room.room import Room, RoomConfig
from till_infinity.utils import topics

ZKP = coin("ZKPUSDT")
OTHER = coin("DIAUSDT")


class Probe(Room):
    """`room` with one call placed on the close of bar `at`, zone `lo..hi` as fractions of it."""

    def __init__(
        self,
        config: RoomConfig,
        at: int,
        lo: float = 1 / 1.036,
        hi: float = 1.0,
        target=0.15,
        coin_id=ZKP.id,
    ):
        super().__init__(config)
        self.at, self.lo, self.hi, self.seen, self.why = at, lo, hi, 0, None
        self.target, self.coin_id = target, coin_id

    def on_bar(self, bar) -> None:
        super().on_bar(bar)
        if bar.bar_type.instrument_id != self.coin_id:
            return
        self.seen += 1
        if self.seen == self.at:
            px = float(bar.close)
            call = Call(self.coin_id, px * self.lo, px * self.hi, self.target, "scanner A")
            self.why = self.calls.place(call, px)


def path(prices: list[float]) -> list[tuple[float, ...]]:
    rows, prev = [], prices[0]
    for px in prices:
        rows.append((prev, max(prev, px) * 1.001, min(prev, px) * 0.999, px, 20_000.0))
        prev = px
    return rows


def run(
    prices,
    *,
    at=2,
    extra=(),
    probe_kw=None,
    probe=None,
    rows=None,
    venue=None,
    places=0,
    min_qty=0.0,
    **cfg,
):
    where = venue or "BINANCE"
    anchor, zkp, other = (
        (
            coin("BTCUSDT", where),
            coin("ZKPUSDT", where, places or 3, min_qty),
            coin("DIAUSDT", where),
        )
        if venue or places or min_qty
        else (BTC, ZKP, OTHER)
    )
    e = engine([anchor, zkp, other], venue=where)
    b, q = bars(zkp, rows or path(prices))
    e.add_data(b)
    e.add_data(q)
    for strategy in extra:
        e.add_strategy(strategy)
    e.add_actor(GaugeReplay(GaugeReplayConfig(every_hour=calm(["ZKPUSDT"]), hours=len(prices))))
    probe = (probe or Probe)(
        RoomConfig(
            instrument_id=anchor.id,
            host_gauges=False,
            manage_step="1-HOUR",
            sell_haircut=0.0,
            track=("ZKPUSDT",),
            **{"capital": 500.0, **cfg},
        ),
        at,
        **{"coin_id": zkp.id, **(probe_kw or {})},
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


#: The fixed-loss sizing these entry tests were written against.
FIXED: dict = {"loss": 10.0, "max_notional": 0.25}


class TestEntry:
    def test_two_legs_sixty_at_the_top_forty_mid_zone_sized_to_lose_ten(self) -> None:
        e, p = run([1.0] * 6, **FIXED)
        buys = orders(e, OrderSide.BUY, OrderType.LIMIT)
        assert p.why == ""
        assert [float(o.price) for o in buys] == [1.0, 0.98263]
        top, mid = (float(o.quantity) for o in buys)
        assert top / (top + mid) == pytest.approx(0.6, abs=0.01)
        (trade,) = p.calls.trades.values()
        assert trade.risk == pytest.approx(10.0, rel=0.01)

    def test_a_small_budget_is_cut_by_the_notional_cap(self) -> None:
        """At 200 of capital a quarter is 50, under the ~95 the 10 loss would buy."""
        e, _ = run([1.0] * 6, capital=200.0, **FIXED)
        notional = sum(
            float(o.quantity) * float(o.price) for o in orders(e, OrderSide.BUY, OrderType.LIMIT)
        )
        assert notional == pytest.approx(50.0, rel=0.01)

    def test_the_control_buys_more_with_the_default_budget(self) -> None:
        e, _ = run([1.0] * 6, **FIXED)
        notional = sum(
            float(o.quantity) * float(o.price) for o in orders(e, OrderSide.BUY, OrderType.LIMIT)
        )
        assert notional > 80.0

    def test_by_default_a_call_risks_about_1pc_of_the_budget_within_a_tenth_of_it(self) -> None:
        """1.02% of 500 is 5.10, which on this zone wants 51.5 of coin: the 10% cap takes 50.

        Each side rounds down by up to a 0.001 step."""

        def bought(e) -> float:
            buys = orders(e, OrderSide.BUY, OrderType.LIMIT)
            return sum(float(o.quantity) * float(o.price) for o in buys)

        e, p = run([1.0] * 6)
        (trade,) = p.calls.trades.values()
        assert 48.5 < bought(e) <= 50.0
        assert 4.8 < trade.risk < 5.0
        wide_e, wide = run([1.0] * 6, max_notional=0.25)
        (control,) = wide.calls.trades.values()
        assert bought(wide_e) > 50.0, "without the cap the same loss buys more"
        assert 4.95 < control.risk <= 5.10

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

    def test_the_sale_posts_one_take_half_card(self, monkeypatch) -> None:
        """Up 11% posts one TOOK HALF card beside the one market sale; a partial that left
        no card is a take profit the reader never hears of."""
        sent: list[dict] = []
        monkeypatch.setattr(room_module.sig, "publish", lambda _s, payload: sent.append(payload))
        run([1.0] * 3 + ramp(1.0, 1.11, 3) + [1.11] * 3, at=2)
        heads = [p["signal"]["head"] for p in sent]
        assert [h for h in heads if "TOOK HALF" in h] == ["💰 TOOK HALF · ZKP/USDT  (Binance Spot)"]

    def test_the_control_under_ten_percent_posts_no_take_half(self, monkeypatch) -> None:
        sent: list[dict] = []
        monkeypatch.setattr(room_module.sig, "publish", lambda _s, payload: sent.append(payload))
        e, _ = run([1.0] * 3 + ramp(1.0, 1.09, 4) + [1.09] * 3)
        assert orders(e, OrderSide.BUY, OrderType.LIMIT, OrderStatus.FILLED)
        assert not [p for p in sent if "TOOK HALF" in p["signal"]["head"]]

    def test_under_ten_percent_nothing_is_sold(self) -> None:
        e, _ = run([1.0] * 3 + ramp(1.0, 1.09, 4) + [1.09] * 3)
        assert not orders(e, OrderSide.SELL, OrderType.MARKET, OrderStatus.FILLED)


def heads(sent: list[dict], verb: str) -> list[str]:
    return [p["signal"]["head"] for p in sent if verb in p["signal"]["head"]]


class CardedProbe(Probe):
    """The probe with its call's BUY card marked sent, as `Room._signal` marks it."""

    def on_bar(self, bar) -> None:
        super().on_bar(bar)
        for trade in self.calls.trades.values():
            trade.carded = True


class TestNews:
    """The trade's news after its BUY card: each posts once, and a control posts none."""

    @pytest.fixture
    def sent(self, monkeypatch) -> list[dict]:
        got: list[dict] = []
        monkeypatch.setattr(room_module.sig, "publish", lambda _s, payload: got.append(payload))
        return got

    def test_the_lower_buy_filling_posts_bought_more(self, sent) -> None:
        """Both legs fill: one card with the new average, after the second."""
        _, p = run([1.0] * 3 + ramp(1.0, 0.975, 3) + [0.975] * 3)
        (trade,) = p.calls.trades.values()
        assert trade.filled > 0
        assert not trade.working
        assert heads(sent, "BOUGHT MORE") == ["📥 BOUGHT MORE · ZKP/USDT  (Binance Spot)"]

    def test_the_control_with_only_the_top_buy_filled_posts_nothing(self, sent) -> None:
        _, p = run([1.0] * 6)
        (trade,) = p.calls.trades.values()
        assert trade.status == "open"
        assert trade.working
        assert not heads(sent, "BOUGHT MORE")

    def test_the_trail_starting_posts_stop_raised_once(self, sent) -> None:
        """Up 25% the trail moves the stop several times; only its start is posted."""
        _, p = run([1.0] * 3 + ramp(1.0, 1.25, 5), probe_kw=TALL)
        (trade,) = p.calls.trades.values()
        assert trade.trailing
        (raised,) = [p for p in sent if "STOP RAISED" in p["signal"]["head"]]
        assert raised["signal"]["setup"] == "Rule A · trailing stop on"

    def test_the_control_under_fifteen_percent_raises_nothing(self, sent) -> None:
        _, p = run([1.0] * 3 + ramp(1.0, 1.12, 4), probe_kw=TALL)
        (trade,) = p.calls.trades.values()
        assert not trade.trailing
        assert not heads(sent, "STOP RAISED")

    def test_a_call_never_filled_posts_not_filled(self, sent) -> None:
        """A zone 5% under the price that never comes, past its 24 hours."""
        _, p = run([1.0] * 30, probe=CardedProbe, probe_kw={"lo": 0.94, "hi": 0.95})
        (gone,) = p.calls.closed
        assert gone.status == "expired"
        assert heads(sent, "NOT FILLED") == ["⌛ NOT FILLED · ZKP/USDT  (Binance Spot)"]

    def test_the_control_a_filled_call_posts_no_not_filled(self, sent) -> None:
        run([1.0] * 30, probe=CardedProbe)
        assert not heads(sent, "NOT FILLED")

    def test_a_buy_the_risk_engine_denies_is_recorded_as_denied(self, monkeypatch) -> None:
        """The cap denies both legs at submit: the call ends `denied: <reason>`, which the
        BUY card reads to say NOT TAKEN; the control under the cap is bought."""
        made = engine

        def capped(*args, **kw):
            e = made(*args, **kw)
            e.kernel.risk_engine.set_max_notional_per_order(ZKP.id, 1)
            return e

        monkeypatch.setattr(sys.modules[__name__], "engine", capped)
        _, p = run([1.0] * 4)
        (gone,) = p.calls.closed
        assert gone.status == "expired"
        assert gone.reason.startswith("denied: ")
        monkeypatch.setattr(sys.modules[__name__], "engine", made)
        _, control = run([1.0] * 4)
        assert next(iter(control.calls.trades.values())).status == "open"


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

    def test_the_bar_that_sells_half_still_sets_the_peak(self) -> None:
        """A bar closing +14% on a +25% high sells half and arms the trail from +25%.

        Dropping that bar's high leaves the entry stop in place, so a fall back to
        entry stops out what the original trailed out above +12%.
        """
        prices = [1.0] * 3 + [1.14] * 3
        flat = path(prices)
        spike = [*flat[:3], (1.0, 1.25, 0.999, 1.14, 20_000.0), *flat[4:]]
        _, p = run(prices, rows=spike, probe_kw=TALL)
        (trade,) = p.calls.trades.values()
        assert trade.partial_done
        assert trade.trailing
        assert trade.stop == pytest.approx(1.25 * 0.9, rel=1e-4)
        _, control = run(prices, rows=flat, probe_kw=TALL)
        (calm,) = control.calls.trades.values()
        assert calm.partial_done
        assert not calm.trailing

    def test_a_new_high_under_the_step_does_not_move_it(self) -> None:
        prices = [1.0] * 3 + ramp(1.0, 1.25, 5)
        _, p = run(prices, partial=0.0, probe_kw=TALL)
        _, q = run([*prices, 1.2505], partial=0.0, probe_kw=TALL)
        assert held_stop(q) == held_stop(p)


class TestVenue:
    def test_a_50_call_buys_in_the_step_where_a_fee_lot_would_cost_100(self) -> None:
        """A 0.1 step at $1 is a $100 fee lot (step x 1000): whole fee lots refused this ~$50
        call outright. Bought in the step, as the original does, both legs are placed."""
        e, p = run([1.0] * 3 + [1.02] * 3, places=1)
        legs = [float(o.quantity) for o in e.cache.orders() if o.side == OrderSide.BUY]
        assert p.why == ""
        assert len(legs) == 2
        assert any(q % 100 for q in legs), "not whole fee lots"
        assert 45 < sum(legs) <= 52

    def test_a_buy_the_fee_would_leave_under_the_minimum_is_lifted_one_step(self) -> None:
        """This call sizes to one 48.4-coin leg; a 0.1% fee in the coin keeps 48.35, which
        floors to 48.3 in a 0.1 step, under a 48.4 minimum, and cannot be sold. One step more,
        48.5, keeps 48.4: inside twice the call's risk and its 50 notional cap, so it is bought."""
        e, p = run([1.0] * 6, places=1, min_qty=48.4)
        assert p.why == ""
        (buy,) = [o for o in e.cache.orders() if o.side == OrderSide.BUY]
        assert float(buy.quantity) == pytest.approx(48.5)

    def test_a_lift_past_the_notional_cap_is_refused(self) -> None:
        """At a 50 minimum the smallest buy that still sells after the fee is 50.1, over the
        50 notional cap at 500 of capital: refused rather than lifted."""
        e, p = run([1.0] * 6, places=1, min_qty=50.0)
        assert p.why.endswith("over the notional cap"), p.why
        assert not [o for o in e.cache.orders() if o.side == OrderSide.BUY]

    def test_the_control_one_step_lower_minimum_buys(self) -> None:
        """At a 48.3 minimum the same 48.3 left after the fee still sells."""
        e, p = run([1.0] * 6, places=1, min_qty=48.3)
        assert p.why == ""
        (buy,) = [o for o in e.cache.orders() if o.side == OrderSide.BUY]
        assert float(buy.quantity) == pytest.approx(48.4)

    def test_a_bybit_stop_triggers_on_trades_and_a_binance_stop_on_the_bid(self) -> None:
        """Bybit's quoted bid is the first level of any changed depth-50 level, often far
        under the market, so a stop reading it sells on nothing; Binance's is the book's."""
        prices = [1.0] * 3 + [1.02] * 3
        e, _ = run(prices)
        binance = {o.emulation_trigger for o in orders(e, OrderSide.SELL, OrderType.STOP_MARKET)}
        assert binance == {TriggerType.BID_ASK}
        e, _ = run(prices, venue="BYBIT")
        bybit = {
            o.emulation_trigger
            for o in e.cache.orders()
            if o.side == OrderSide.SELL and o.order_type == OrderType.STOP_MARKET
        }
        assert bybit == {TriggerType.LAST_PRICE}

    def test_a_sale_asks_for_no_more_coin_than_the_wallet_has_free(self, monkeypatch) -> None:
        """A sell for more than the wallet holds is refused whole and the long stays; a fee
        taken in the coin, or coin moved out, leaves less than the fills say."""
        _, p = run([1.0] * 3 + [1.02] * 3)
        (trade,) = p.calls.trades.values()
        instrument = p.cache.instrument(ZKP.id)
        whole = p.calls._sale_qty(trade, instrument)
        assert whole > 10
        real = _spot._free

        def less(strategy, venue, currency):
            if currency == instrument.base_currency:
                return Money(10.0, currency)
            return real(strategy, venue, currency)

        monkeypatch.setattr(_spot, "_free", less)
        assert p.calls._sale_qty(trade, instrument) == pytest.approx(10.0)
        assert p.calls._sell_qty(trade, instrument) == whole, "what is held does not shrink"


class Locked(Probe):
    """`room` told to sell everything at bar `sell_at`."""

    sell_at = 4

    def on_bar(self, bar) -> None:
        super().on_bar(bar)
        if bar.bar_type.instrument_id == ZKP.id and self.seen == self.sell_at:
            (trade,) = self.calls.trades.values()
            self.calls.sell_all(trade, "max hold 14 days")


class Unguarded(Probe):
    """`room` whose stop and target vanish at bar `drop_at`, as a lost emulated order."""

    drop_at = 4

    def on_bar(self, bar) -> None:
        super().on_bar(bar)
        if bar.bar_type.instrument_id == ZKP.id and self.seen == self.drop_at:
            (trade,) = self.calls.trades.values()
            self.calls._cancel(trade.stop_id)
            self.calls._cancel(trade.target_id)
            trade.stop_id = trade.target_id = ""


def no_coin_free(monkeypatch) -> None:
    real = _spot._free

    def locked(strategy, venue, currency):
        if currency.code == "ZKP":
            return Money(0, currency)
        return real(strategy, venue, currency)

    monkeypatch.setattr(_spot, "_free", locked)


class TestNotFree:
    """Coin locked by a working sell, or a wallet update not yet in, is held, not gone."""

    PRICES: ClassVar[list[float]] = [1.0] * 3 + [1.02] * 5

    def test_held_but_not_free_the_trade_stays_live_under_its_stop(self, monkeypatch) -> None:
        no_coin_free(monkeypatch)
        e, p = run(self.PRICES, probe=Locked)
        (trade,) = p.calls.trades.values()
        assert trade.status == "open"
        assert p.calls._order_working(trade.stop_id)
        assert trade.retry == "max hold 14 days"
        assert not orders(e, OrderSide.SELL, OrderType.MARKET)

    def test_free_coin_is_sold(self) -> None:
        e, p = run(self.PRICES, probe=Locked)
        assert len(orders(e, OrderSide.SELL, OrderType.MARKET, OrderStatus.FILLED)) == 1
        assert not p.calls.trades

    def test_truly_flat_finishes(self, monkeypatch) -> None:
        no_coin_free(monkeypatch)
        monkeypatch.setattr(room_calls, "holding", lambda position: Decimal(0))
        e, p = run(self.PRICES, probe=Locked)
        assert not p.calls.trades
        assert not orders(e, OrderSide.SELL, OrderType.MARKET)

    def test_the_half_waits_for_free_coin_rather_than_being_given_up(self, monkeypatch) -> None:
        """Marked done on a locked wallet, the +10% sale would never be asked again."""
        no_coin_free(monkeypatch)
        e, p = run([1.0] * 3 + ramp(1.0, 1.11, 3) + [1.11] * 2)
        (trade,) = p.calls.trades.values()
        assert not trade.partial_done
        assert not orders(e, OrderSide.SELL, OrderType.MARKET)

    def test_an_open_trade_that_lost_its_stop_is_protected_again(self) -> None:
        _, p = run(self.PRICES, probe=Unguarded)
        (trade,) = p.calls.trades.values()
        assert p.calls._order_working(trade.stop_id)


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
            track=("ZKPUSDT",), **{"capital": 500.0, **cfg},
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

    def test_the_halt_reaches_the_dm_and_the_control_says_nothing(self, monkeypatch) -> None:
        """A halt used to reach only the log; it now says the reading and that it resets by
        hand. At a 10% halt the same fall trips nothing and sends nothing."""
        from till_infinity.strategies import _signal as sig

        sent: list[dict] = []
        real = sig.publish
        monkeypatch.setattr(sig, "publish", lambda s, p: (sent.append(p), real(s, p))[1])
        run_with_other(self.FALL, loss=40.0, max_notional=1.0, drawdown=0.05)
        (trip,) = [p for p in sent if "kill switch" in p["title"]]
        assert trip["title"].startswith("🛑 Binance longs kill switch: equity ")
        assert trip["body"] == "selling the longs, resets by hand"
        sent.clear()
        run_with_other(self.FALL, loss=40.0, max_notional=1.0, drawdown=0.10)
        assert not [p for p in sent if "kill switch" in p["title"]]

    def test_a_halted_rule_takes_no_new_call(self) -> None:
        _, p = run_with_other(self.FALL, loss=40.0, max_notional=1.0, drawdown=0.05)
        assert p.calls.place(Call(OTHER.id, 0.9, 0.93, 0.15, "scanner A"), 0.93) == "halted"


def scan(cfg=None, **gauges):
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
            **{
                "instrument_id": BTC.id, "host_gauges": False, "manage_step": "1-HOUR",
                "sell_haircut": 0.0, "track": ("ZKPUSDT",), **(cfg or {}),
            }
        )
    )  # fmt: skip
    e.add_strategy(room)
    e.run()
    return e, room


class TestClock:
    """The rule is hourly; a desk under 15 minutes is refused at start, never run."""

    @staticmethod
    def clock(spec: str):
        from nautilus_trader.model.data import BarType

        return BarType.from_str(f"{BTC.id}-{spec}-LAST-EXTERNAL")

    def test_a_5_minute_desk_stops_at_start_and_scans_nothing(self) -> None:
        _, room = scan({"bar_type": self.clock("5-MINUTE")})
        assert room.signals == []
        assert "under 15 minutes" in room.too_short()

    def test_a_5_minute_exit_clock_is_refused_too(self) -> None:
        _, room = scan({"manage_step": "5-MINUTE"})
        assert room.signals == []

    @pytest.mark.parametrize("spec", ["15-MINUTE", "1-HOUR"])
    def test_the_control_15_minute_and_hourly_desks_scan(self, spec) -> None:
        _, room = scan({"bar_type": self.clock(spec)})
        assert [s["shape"] for s in room.signals] == ["A"]

    def test_the_leaf_declares_no_clock_under_15_minutes(self) -> None:
        from till_infinity.node.desks import SECONDS
        from till_infinity.strategies._leaves import BY_RULE

        assert all(SECONDS[c] >= 15 * 60 for c in BY_RULE["room"].clocks)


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


class Refusing(Probe):
    """`room` whose market sales the venue refuses `refuse` times, as a denial."""

    refuse = 0
    halt_on_entry = False

    def __init__(self, *a, **kw) -> None:
        super().__init__(*a, **kw)
        self.attempts = 0
        self.record_at_first_buy: bytes | None = None

    def on_bar(self, bar) -> None:
        super().on_bar(bar)
        if self.halt_on_entry and self.seen == self.at and bar.bar_type.instrument_id == ZKP.id:
            self.calls.halt.halted = "test"

    def submit_order(self, order, *a, **kw) -> None:
        if order.side == OrderSide.BUY and self.record_at_first_buy is None:
            self.record_at_first_buy = self.cache.get(self._key("calls")) or b""
        if order.side == OrderSide.SELL and order.order_type == OrderType.MARKET:
            self.attempts += 1
            if self.attempts <= self.refuse:
                self.on_order_denied(SimpleNamespace(client_order_id=order.client_order_id))
                return
        super().submit_order(order, *a, **kw)


def refusing(refuse: int, halt_on_entry: bool = False):
    return type("R", (Refusing,), {"refuse": refuse, "halt_on_entry": halt_on_entry})


def stops(e, status=None):
    return orders(e, OrderSide.SELL, OrderType.STOP_MARKET, status)


def working(order) -> bool:
    return order.is_open or getattr(order, "is_emulated", False)


class TestRefusedSale:
    """A sale the venue refuses must leave the coin under a stop, then be tried again."""

    HOLD = [1.0] * (3 + 14 * 24 + 4)

    def test_a_refused_time_stop_is_protected_and_sold_on_the_next_bar(self) -> None:
        e, p = run(self.HOLD, probe=refusing(1))
        assert p.attempts == 2
        assert len(stops(e)) >= 2, "the stop is placed again after the refusal"
        assert not e.cache.positions_open(instrument_id=ZKP.id)
        assert p.calls.closed[-1].reason.startswith("max hold")

    def test_the_retries_stop_at_the_bound_and_leave_a_working_stop(self) -> None:
        e, p = run(self.HOLD + [1.0] * 12, probe=refusing(100))
        assert p.attempts == SALE_RETRIES + 1
        assert e.cache.positions_open(instrument_id=ZKP.id)
        assert any(working(o) for o in stops(e))

    def test_the_control_sells_first_time_with_one_stop(self) -> None:
        e, p = run(self.HOLD, probe=refusing(0))
        assert p.attempts == 1
        assert len(stops(e)) == 1


class TestHaltRace:
    """A leg filling once the rule is halted is sold, never protected and held."""

    def test_a_leg_filling_while_halted_is_sold_and_never_given_a_stop(self) -> None:
        e, _ = run([1.0] * 6, probe=refusing(0, halt_on_entry=True))
        assert orders(e, OrderSide.BUY, status=OrderStatus.FILLED)
        assert not stops(e)
        assert not e.cache.positions_open(instrument_id=ZKP.id)

    def test_while_halted_a_refused_sale_is_tried_again_every_bar(self) -> None:
        """Past the retry bound the halt keeps selling: the bound is for an unhalted rule."""
        _, p = run([1.0] * 20, probe=refusing(100, halt_on_entry=True))
        assert p.attempts > SALE_RETRIES + 1

    def test_the_control_unhalted_fill_gets_its_stop_and_is_held(self) -> None:
        e, _ = run([1.0] * 6, probe=refusing(0))
        assert stops(e)
        assert e.cache.positions_open(instrument_id=ZKP.id)


class Forgetful(Probe):
    """`room` that loses its record after the fill, as a restart before a save would."""

    forget_at = 4

    def on_bar(self, bar) -> None:
        super().on_bar(bar)
        if bar.bar_type.instrument_id != ZKP.id:
            return
        if self.seen == self.forget_at - 1:
            # An order of this strategy that its record does not hold.
            self.stray = self.order_factory.limit(
                instrument_id=ZKP.id, order_side=OrderSide.BUY, quantity=ZKP.make_qty(10),
                price=ZKP.make_price(0.5), time_in_force=TimeInForce.GTC,
            )  # fmt: skip
            self.submit_order(self.stray)
        if self.seen != self.forget_at:
            return
        trade = self.calls.trades[str(ZKP.id)]
        if self.forget:
            self.calls._cancel(trade.stop_id)
            self.calls._cancel(trade.target_id)
            self.calls.trades.clear()
            self.calls._owner.clear()
        self.calls.reconcile()


class TestRestart:
    def test_the_call_is_saved_before_its_first_leg_is_sent(self) -> None:
        _, p = run([1.0] * 4, probe=refusing(0))
        assert str(ZKP.id).encode() in p.record_at_first_buy

    def test_a_held_coin_missing_from_the_record_is_adopted_and_protected(self) -> None:
        e, p = run([1.0] * 8, probe=type("F", (Forgetful,), {"forget": True}))
        assert p.calls.trades[str(ZKP.id)].source == "adopted"
        assert any(working(o) for o in stops(e))
        assert e.cache.order(p.stray.client_order_id).status == OrderStatus.CANCELED

    def test_a_leftover_under_the_venue_minimum_gets_no_stop_on_restart(self, monkeypatch):
        """FF's 2 coins and RVN's 145 outlived their stopped trades and were re-adopted; each
        restart put a stop on them and Binance refused the sale, -1013 NOTIONAL. Dust now
        leaves the record with no stop, no close card and no place under the cap."""
        reconcile = room_calls.Calls.reconcile

        def dusty(self, *args, **kwargs):
            self._dust = lambda trade: True
            reconcile(self, *args, **kwargs)

        monkeypatch.setattr(room_calls.Calls, "reconcile", dusty)
        e, p = run([1.0] * 8, probe=type("F", (Forgetful,), {"forget": True}))
        assert p.calls.trades == {}
        assert not any(working(o) for o in stops(e))
        assert all(t.instrument != str(ZKP.id) for t in p.calls.closed)

    def test_the_control_with_its_record_keeps_its_trade_and_stop(self) -> None:
        e, p = run([1.0] * 8, probe=type("F", (Forgetful,), {"forget": False}))
        assert p.calls.trades[str(ZKP.id)].source == "scanner A"
        assert len(stops(e)) == 1
        assert e.cache.order(p.stray.client_order_id).status == OrderStatus.CANCELED


class Cooled(Probe):
    """`room` whose bet the basket took off just before the call."""

    def on_bar(self, bar) -> None:
        if bar.bar_type.instrument_id == ZKP.id and self.seen + 1 == self.at and self.cool:
            now = self.clock.timestamp_ns()
            overlap.cool(self.cache, [(ZKP.id, 1)], now + 3_600_000_000_000, now)
        super().on_bar(bar)


class TestSharedGates:
    """The basket's cooldown and the volatility-state settings refuse room like any rule."""

    def test_a_cooled_bet_is_refused_with_the_baskets_reason(self) -> None:
        _, p = run([1.0] * 4, probe=type("C", (Cooled,), {"cool": True}))
        assert p.why == "the basket took this bet off minutes ago"

    def test_the_control_uncooled_is_placed(self) -> None:
        _, p = run([1.0] * 4, probe=type("C", (Cooled,), {"cool": False}))
        assert p.why == ""

    def test_a_state_setting_refuses_until_the_state_is_known(self, monkeypatch) -> None:
        monkeypatch.setenv("TRADING_VOL_STATES_FOR_ROOM", "calm")
        _, p = run([1.0] * 4)
        assert p.why.startswith("volatility state is not known yet")


class Asker(Strategy):
    """Publishes the basket's close request for every open position on bar `at` of ZKP."""

    def __init__(self, at: int) -> None:
        super().__init__(StrategyConfig(strategy_id="Asker-1"))
        self.at, self.seen = at, 0

    def on_start(self) -> None:
        self.subscribe_bars(BarType.from_str(f"{ZKP.id}-1-HOUR-LAST-EXTERNAL"))

    def on_bar(self, bar) -> None:
        self.seen += 1
        if self.seen != self.at:
            return
        for position in self.cache.positions_open():
            topics.publish(self, topics.COMMANDS, {
                "shape": "basket.close", "gate": "basket", "why": "the open book is down",
                "position_id": str(position.id),
            })  # fmt: skip


class TestClosedByTheBook:
    """On 2026-12-27 the sweeper closed a room position and room, not seeing the fill as its
    own, later booked it as `TRAILING STOP` at -9.3R with nothing sold (pct -1)."""

    UP = [1.0] * 3 + [1.03] * 8

    def _run(self, ask: int | None):
        sweeper = Sweeper(SweeperConfig(order_id_tag="BOOK", orphans=False, cooldown_minutes=0))
        extra = (sweeper,) if ask is None else (sweeper, Asker(ask))
        return run(self.UP, extra=extra, partial=0.0)

    def test_room_books_the_close_with_the_books_reason_and_the_positions_pnl(self) -> None:
        e, p = self._run(ask=7)
        assert not p.calls.trades, "nothing left open in room's record"
        (trade,) = p.calls.closed
        assert trade.reason == "closed by book: asked by basket: the open book is down"
        (position,) = e.cache.positions_closed(instrument_id=ZKP.id)
        assert trade.pnl == pytest.approx(float(position.realized_pnl))
        assert trade.pnl > 0, "sold at 1.03 against a 1.0 entry"
        assert not [o for o in e.cache.orders_open(instrument_id=ZKP.id) if o.is_reduce_only]
        assert not e.cache.orders_emulated(instrument_id=ZKP.id), "room's stop went with it"

    def test_the_control_with_no_request_the_trade_stays_open(self) -> None:
        _, p = self._run(ask=None)
        assert list(p.calls.trades) == [str(ZKP.id)]
        assert not p.calls.closed
