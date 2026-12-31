# ruff: noqa: RUF001 - the golden texts carry the real minus, dash and times signs sent
"""Trade signals: what a reader is shown, when it is published, and how it reaches the chat.

The golden texts pin the message a person acts on: every price is the placed order's own at
the instrument's tick, and a line appears only when it applies. The engine tests publish
through the rules themselves, once per entry, with controls where nothing is placed. The
routing tests go through the Announcer on a real `MessageBus`, past a spent alert cap.
"""

from __future__ import annotations

import os
from decimal import Decimal
from typing import Any

import pytest
from _room_kit import BTC, GaugeReplay, GaugeReplayConfig, bars, calm, coin, engine, quiet_base
from nautilus_trader.common.actor import Actor
from nautilus_trader.common.component import TestClock
from nautilus_trader.model.enums import OrderSide, OrderType
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.component import TestComponentStubs

from till_infinity.notifications import Channel, Delivery, Settings, TelegramNotifier
from till_infinity.notifications.announcer import Announcer, AnnouncerConfig
from till_infinity.notifications.signals import is_signal, plain, render
from till_infinity.risk.room import actors
from till_infinity.strategies.nfi import _nfi, nfi_v2, nfi_v3, nfi_v6
from till_infinity.strategies.room import _signal
from till_infinity.strategies.room._calls import Rules, Trade
from till_infinity.strategies.room.room import Room, RoomConfig, zone
from till_infinity.utils import topics

ME = coin("MEUSDT")
PAIR = TestInstrumentProvider.btcusdt_binance()
LEGS = [(0.03196, 600.0), (0.0314, 400.0)]
UP = {"d30": 0.04, "d7": 0.01}


def trade(source: str, size: float = 1.0, target: float = 0.15, **kw: Any) -> Trade:
    lo, hi = zone(0.03196)
    return Trade(
        id=1, instrument=str(ME.id), source=source, lo=lo, hi=hi, stop=0.02868,
        first_stop=0.02868, target_pct=target, added_ms=0, size=size, **kw,
    )  # fmt: skip


def text(payload: dict) -> str:
    return plain(payload["signal"])


ROOM_A = """\
🟢 BUY · ME/USDT  (Binance Spot)
Rule A · sleeping coin wakes up

Buy zone   0.03085 – 0.03196
  60% at 0.03196 · 40% at 0.03140
Stop       0.02868   (−7.0% below the zone)
Take half  0.03491   (+10%)
Target     0.03650   (+15%)

Trailing stop 10% below the high after +15%
Exit after 14 days · unfilled buys cancel after 24 h
BTC +4% (30d) · +1% (7d)

Not financial advice · ROOM"""


class TestRoomText:
    def test_rule_a_names_the_zone_the_legs_the_stop_and_both_exits(self) -> None:
        assert text(_signal.entry(ME, trade("scanner A"), LEGS, Rules(), btc=UP)) == ROOM_A

    def test_rule_a2_has_its_own_setup_and_its_30pc_target(self) -> None:
        got = text(_signal.entry(ME, trade("scanner A2", target=0.30), LEGS, Rules(), btc=UP))
        assert got == ROOM_A.replace(
            "Rule A · sleeping coin wakes up", "Rule A2 · back at the floor after a pump"
        ).replace("Target     0.03650   (+15%)", "Target     0.04126   (+30%)")

    def test_a_loud_signal_states_its_size_and_its_volume(self) -> None:
        loud = trade("scanner A loud bounce", size=0.1)
        btc = {"d30": -0.18, "d7": 0.06}
        got = text(_signal.entry(ME, loud, LEGS, Rules(), btc=btc, volx=3.6))
        assert (
            got
            == """\
🟢 BUY · ME/USDT  (Binance Spot)
Rule A · sleeping coin wakes up

Buy zone   0.03085 – 0.03196
  60% at 0.03196 · 40% at 0.03140
Stop       0.02868   (−7.0% below the zone)
Take half  0.03491   (+10%)
Target     0.03650   (+15%)
Size       10% of normal · loud-volume test · BTC bounce

Trailing stop 10% below the high after +15%
Exit after 14 days · unfilled buys cancel after 24 h
BTC −18% (30d) · +6% (7d)
⚠️ Volume 3.6× normal

Not financial advice · ROOM"""
        )

    def test_the_volume_warning_is_for_a_loud_signal_only(self) -> None:
        """The control: the same volume reading on a signal not tagged loud shows no warning."""
        got = text(_signal.entry(ME, trade("scanner A"), LEGS, Rules(), btc=UP, volx=3.6))
        assert got == ROOM_A

    def test_a_bounce_at_full_size_says_so_and_nothing_else_changes(self) -> None:
        got = text(_signal.entry(ME, trade("scanner A bounce"), LEGS, Rules(), btc=UP))
        assert got == ROOM_A.replace(
            "Target     0.03650   (+15%)\n",
            "Target     0.03650   (+15%)\nSize       full · BTC bounce\n",
        )

    def test_one_leg_is_a_buy_price_and_the_stop_is_measured_from_it(self) -> None:
        got = text(_signal.entry(ME, trade("scanner A"), LEGS[:1], Rules()))
        assert "Buy at     0.03196\nStop       0.02868   (−10.3% below the buy)" in got
        assert "Buy zone" not in got
        assert "BTC" not in got

    def test_no_partial_and_no_trail_drop_their_lines(self) -> None:
        got = text(_signal.entry(ME, trade("scanner A"), LEGS, Rules(partial=0.0, trail=0.0)))
        assert "Take half" not in got
        assert "Trailing" not in got
        assert "Target     0.03650" in got

    def test_a_price_is_printed_at_the_tick_not_as_a_float(self) -> None:
        legs = [(0.037110000000000004, 600.0), (0.0314, 400.0)]
        got = text(_signal.entry(ME, trade("scanner A"), legs, Rules()))
        assert "60% at 0.03711 ·" in got
        assert "0.0371100" not in got

    def test_a_closed_trade_reports_its_result_in_percent_and_r(self) -> None:
        done = trade(
            "scanner A", entry=0.031736, pnl=1.32, cost=31.74, risk=1.05,
            reason="TARGET +15%", status="closed",
        )  # fmt: skip
        assert (
            text(_signal.closed(ME, done))
            == """\
✅ CLOSED · ME/USDT  (Binance Spot)
Rule A · target hit

Bought     0.03174 average
Result     +4.2% · +1.26R

Not financial advice · ROOM"""
        )

    def test_a_take_half_says_what_was_sold_and_what_the_rest_keeps(self) -> None:
        """BABY sold half at +10% on 2026-12-30 and no card went out: the reader saw the take
        profit only on the other bot. The rest's stop and target are the ones still working."""
        held = trade("scanner A2", entry=0.031736, target=0.30, status="open")
        assert (
            text(_signal.took_part(ME, held, 0.03491, Rules()))
            == """\
💰 TOOK HALF · ME/USDT  (Binance Spot)
Rule A2 · Take half at +10%

Bought     0.03174 average
Sold       50% at 0.03491   (+10.0%)
Rest       stop 0.02868 · target 0.04126

Not financial advice · ROOM"""
        )

    def test_a_lower_buy_filling_restates_the_levels_off_the_new_average(self) -> None:
        held = trade("scanner A", entry=0.03174, status="open")
        assert (
            text(_signal.news(ME, held, "added", Rules()))
            == """\
📥 BOUGHT MORE · ME/USDT  (Binance Spot)
Rule A · lower buy filled

Bought     0.03174 average
Stop       0.02868   (−9.6%)
Take half  0.03492   (+10%)
Target     0.03651   (+15%)

Not financial advice · ROOM"""
        )

    def test_a_call_never_filled_shows_its_zone(self) -> None:
        gone = trade("scanner A", status="expired")
        assert text(_signal.news(ME, gone, "expired", Rules())).splitlines()[:5] == [
            "⌛ NOT FILLED · ME/USDT  (Binance Spot)",
            "Rule A · no order filled in time, orders cancelled",
            "",
            "Zone       0.03085 – 0.03196",
            "",
        ]

    def test_a_buy_denied_by_the_position_cap_is_posted_not_taken(self) -> None:
        """ZRX on 2026-12-29 posted BUY while the desk's cap denied it; the card now says so."""
        why = "denied: 8 open on BINANCE, TRADING_MAX_POSITIONS is 8"
        got = text(_signal.entry(ME, trade("scanner A"), LEGS, Rules(), refused=why))
        assert got.splitlines()[0] == "⚪ NOT TAKEN · ME/USDT  (Binance Spot)"
        assert "Not taken: the desk's position limit is full" in got

    def test_an_exchange_rejection_says_the_exchange_refused(self) -> None:
        """The exchange's own text stays in the log; the public card says only who refused."""
        assert _signal.plain("rejected: insufficient balance") == "the exchange refused the order"

    def test_the_daily_report_goes_to_the_dm_with_each_rule_s_share(self) -> None:
        """A `trade` alert, not a signal, so it reaches the operator's DM and not the channel;
        each rule's closes and open moves are split so A and A2 can be told apart."""
        won = trade("scanner A loud", entry=0.031736, pnl=3.0, status="closed", opened_ms=1)
        lost = trade("scanner A2 bounce", entry=0.031736, pnl=-4.95, status="closed")
        held = trade("scanner A2", entry=0.03174, status="open")
        got = _signal.daily(ME, 2, [won, lost], [("THEUSDT", 0.0333, 1, held)])
        assert not is_signal(got)
        assert got["fields"]["shape"] == "trade"
        assert got["title"] == "📊 Room's day · Binance Spot"
        assert got["body"].splitlines() == [
            "Opened 2 · closed 2",
            "Result −$1.95 (1 won · 1 lost)",
            "Rule A: 1 closed +$3.00",
            "Rule A2: 1 closed −$4.95 · 1 open, average +4.9%",
            "THEUSDT +4.9% (stop −13.9% · target +9.6%)",
        ]

    def test_the_daily_report_leads_with_the_market_line(
        self,
    ) -> None:
        """The market line is room's own reading of both sides, so a quiet day still says
        why nothing was bought."""
        from till_infinity.risk.room import actors

        now = 1_800_000_000_000
        gauges = {
            actors.BTC: {"d30": 0.012, "d7": 0.048, "at": now},
            actors.MOOD: {"mood": 0.52, "at": now},
        }
        line = _signal.market_line(
            gauges, now, "", ("pump", "pump day 2026-12-30 until 2027-01-06")
        )
        assert line == (
            "Market: BTC +4.8% 7d · +1.2% 30d · mood 52% · longs open · "
            "shorts resting (pump day 2026-12-30 until 2027-01-06)"
        )
        shut = _signal.market_line({}, now, "btc_unmeasured", None)
        assert shut == "Market: longs closed (BTC unread)"
        got = _signal.daily(ME, 0, [], [], line)
        assert got["body"].splitlines() == [line, "Opened 0 · closed 0"]

    def test_the_daily_report_fires_at_the_first_midnight_after_a_start(self) -> None:
        """Started at 22:30, the report comes at 00:00 that night and each midnight after. It
        first came a day late, and a restart every day meant it never came at all."""
        from datetime import timedelta
        from types import SimpleNamespace

        import pandas as pd

        clock = TestClock()
        start = pd.Timestamp("2026-12-30 22:30", tz="UTC")
        clock.set_time(start.value)
        fired: list[pd.Timestamp] = []
        room = SimpleNamespace(clock=clock, id="Room-TEST")
        room._next_day = lambda: Room._next_day(room)
        room._daily = lambda event: fired.append(pd.Timestamp(event.ts_event, tz="UTC"))
        Room._day_timer(room)
        for event in clock.advance_time((start + timedelta(hours=50)).value):
            event.handle()
        assert fired == [
            pd.Timestamp("2026-12-31 00:00", tz="UTC"),
            pd.Timestamp("2027-01-01 00:00", tz="UTC"),
            pd.Timestamp("2027-01-02 00:00", tz="UTC"),
        ]


class TestNfiText:
    def test_v3_with_no_stop_says_so_above_its_exits(self) -> None:
        """A BUY with no Stop row read as a stop left out, and its close as "stop hit"."""
        v3 = nfi_v3
        got = text(_nfi.entry_signal(PAIR, v3.RULE, 43712.5, "e1+e3", 0.0, v3.EXITS))
        exits = (
            "Exits      sell signal · take profit from 44149.62 (+1%) as RSI cools"
            " · trailing from 45242.44 (+3.5%)"
        )
        assert got == (
            "🟢 BUY · BTC/USDT  (Binance Spot)\n5m · signal e1+e3\n\n"
            "Entry      43712.50   (market, at the 5m close)\n"
            "Stop       none · exits by rule\n"
            f"{exits}\n\nNot financial advice · NFI v3"
        )

    def test_v6_states_its_own_exits(self) -> None:
        got = text(_nfi.entry_signal(PAIR, nfi_v6.RULE, 43712.5, "c4", 0.0, nfi_v6.EXITS))
        assert got.endswith(
            "Exits      sell signal · take profit from 44149.62 (+1%) as RSI cools"
            " · pump and trend exits"
            "\n\nNot financial advice · NFI v6"
        )

    def test_v2_with_no_stop_says_so_too(self) -> None:
        got = text(_nfi.entry_signal(PAIR, nfi_v2.RULE, 43712.5, "e2", 0.0, nfi_v2.EXITS))
        assert (
            got
            == """\
🟢 BUY · BTC/USDT  (Binance Spot)
5m · signal e2

Entry      43712.50   (market, at the 5m close)
Stop       none · exits by rule
Exits      sell signal only · no target

Not financial advice · NFI v2"""
        )

    def test_the_trend_line_shows_the_4h_and_1d_readings_under_the_entry(self) -> None:
        """The readings a reader can check on a chart, and nothing else of the gate; the
        control above, with none, has no Trend line."""
        line = "4h ⬆️ · 1d ⬇️"
        args = (PAIR, nfi_v2.RULE, 43712.5, "e2", 0.0, nfi_v2.EXITS, None, line)
        got = text(_nfi.entry_signal(*args))
        assert "\nEntry      43712.50   (market, at the 5m close)\nTrend      4h ⬆️ · 1d ⬇️\n" in got
        assert "\nBTC" not in got

    def test_btc_trend_sits_under_the_coins_own(self) -> None:
        """The market leader's 4h and 1d readings, on their own row so they are never read as
        the coin's; the test above, with none, has no BTC row."""
        args = (PAIR, nfi_v2.RULE, 43712.5, "e2", 0.0, nfi_v2.EXITS, None, "4h ⬇️", "4h ⬆️ · 1d ⬇️")
        got = text(_nfi.entry_signal(*args))
        assert "\nTrend      4h ⬇️\nBTC        4h ⬆️ · 1d ⬇️\nStop" in got

    def test_a_stop_shows_its_price_and_its_distance_below_the_entry(self) -> None:
        """A desk with a stop says where it sits, as room's entries do; the control above, with
        none, says it has none. Without the row a reader cannot tell a stopped trade from one
        the rule closed."""
        got = text(_nfi.entry_signal(PAIR, nfi_v2.RULE, 43712.5, "e2", 0.07, nfi_v2.EXITS))
        assert "\nStop       40652.62   (\u22127.0% below entry)\n" in got
        assert got.index("Entry ") < got.index("Stop ") < got.index("Exits ")

    def test_a_close_names_the_exit_and_the_move(self) -> None:
        got = text(_nfi.close_signal(PAIR, "nfi_v3", 43712.5, 45001.07, "target_profit_t_2"))
        assert (
            got
            == """\
✅ CLOSED · BTC/USDT  (Binance Spot)
5m · take profit (target_profit_t_2)

Bought     43712.50
Sold       45001.07
Result     +2.9% before fees

Not financial advice · NFI v3"""
        )


def test_telegram_html_escapes_every_line_and_bolds_the_first() -> None:
    payload = topics.signal(strategy="R&D", head="🟢 BUY · A<B", instrument="x", setup="a & b")
    assert render(payload["signal"]) == (
        "<b>🟢 BUY · A&lt;B</b>\na &amp; b\n\nNot financial advice · R&amp;D"
    )


# ---- published by the rules, once per entry ----


class Catcher(Actor):
    def __init__(self) -> None:
        super().__init__()
        self.got: list[dict] = []

    def on_start(self) -> None:
        topics.subscribe(self, topics.ALERTS, self._take)

    def _take(self, payload: dict) -> None:
        if is_signal(payload):
            self.got.append(payload)


def room_scan(usdt: float = 10_000.0, rows=None, cfg: dict | None = None, **gauges: Any):
    zkp = coin("ZKPUSDT")
    rows = (rows or quiet_base()) + [(1.055, 1.06, 1.05, 1.055, 20_000.0)] * 3
    e = engine([BTC, zkp], usdt=usdt)
    b, q = bars(zkp, rows)
    e.add_data(b)
    e.add_data(q)
    e.add_actor(
        GaugeReplay(GaugeReplayConfig(every_hour=calm(["ZKPUSDT"], **gauges), hours=len(rows)))
    )
    catcher = Catcher()
    e.add_actor(catcher)
    config = RoomConfig(
        instrument_id=BTC.id, host_gauges=False, manage_step="1-HOUR", sell_haircut=0.0,
        track=("ZKPUSDT",), **(cfg or {}),
    )  # fmt: skip
    room = Room(config)
    e.add_strategy(room)
    e.run()
    return e, room, catcher.got


class TestRoomPublishes:
    def test_a_placed_call_posts_one_entry_carrying_its_orders_prices(self) -> None:
        e, _, got = room_scan()
        buys = [o for o in e.cache.orders() if o.side == OrderSide.BUY]
        assert [o.order_type for o in buys] == [OrderType.LIMIT, OrderType.LIMIT]
        assert [p["fields"]["shape"] for p in got] == [topics.Signal.ENTRY]
        rows = dict(map(tuple, got[0]["signal"]["rows"]))
        legs = rows[""]
        assert all(f"at {o.price}" in legs for o in buys)
        assert got[0]["signal"]["strategy"] == "ROOM"

    def test_a_shut_market_posts_nothing(self) -> None:
        _, room, got = room_scan(**{actors.MOOD: {"mood": 0.3}})
        assert room.signals == []
        assert got == []

    def test_a_call_refused_for_cash_posts_its_plan_as_not_taken(self) -> None:
        """The scan takes the shape; the buy is refused for want of cash. No order, and one post
        saying so, on the signal shape the hourly guard paces."""
        e, room, got = room_scan(usdt=1.0)
        assert [s["taken"] for s in room.signals] == [True]
        assert not [o for o in e.cache.orders() if o.side == OrderSide.BUY]
        assert [p["fields"]["shape"] for p in got] == [topics.Signal.ENTRY]
        lines = text(got[0]).splitlines()
        assert lines[0] == "⚪ NOT TAKEN · ZKP/USDT  (Binance Spot)"
        assert "Not taken: not enough free cash" in lines

    def test_a_loud_call_at_the_500_budget_is_bought_at_the_venue_minimum(self) -> None:
        """10% of a 1.02% loss on 500 is 0.51, about 4.84 of coin against a 5 minimum: lifted to
        the smallest buy that clears it and sells back after the fee, and posted as a buy."""
        e, room, got = room_scan(rows=quiet_base(burst=20.0), cfg={"capital": 500.0})
        assert [(s["loud"], s["taken"]) for s in room.signals] == [(True, True)]
        (buy,) = [o for o in e.cache.orders() if o.side == OrderSide.BUY]
        notional = float(buy.quantity) * float(buy.price)
        assert 5.25 <= notional < 5.7
        (trade,) = room.calls.trades.values()
        assert 0.51 < trade.risk < 2 * 0.51
        assert [text(p).splitlines()[0] for p in got] == ["🟢 BUY · ZKP/USDT  (Binance Spot)"]
        assert "Size       10% of normal · loud-volume test" in text(got[0])

    def test_a_loud_call_at_the_default_budget_keeps_its_two_leg_zone(self) -> None:
        """At 2,000 the same 10% call's 40% leg clears the 5 minimum, so the zone is bought
        60/40 as the signal names it rather than collapsed to one buy at its top."""
        e, _, got = room_scan(rows=quiet_base(burst=20.0))
        buys = sorted(
            (o for o in e.cache.orders() if o.side == OrderSide.BUY), key=lambda o: -float(o.price)
        )
        assert len(buys) == 2
        top, low = (float(o.quantity) * float(o.price) for o in buys)
        assert top / (top + low) == pytest.approx(0.6, abs=0.03)
        assert "Buy zone" in text(got[0])

    def test_the_control_a_call_needing_over_twice_its_risk_is_refused_and_posted(self) -> None:
        """At a 4% loud size the call means 0.20 at risk and the minimum costs 0.59: refused."""
        e, room, got = room_scan(
            rows=quiet_base(burst=20.0), cfg={"capital": 500.0, "loud_size": 0.04}
        )
        assert [(s["loud"], s["taken"]) for s in room.signals] == [(True, True)]
        assert not [o for o in e.cache.orders() if o.side == OrderSide.BUY]
        (post,) = got
        assert "Not taken: below the exchange minimum at this budget" in text(post).splitlines()

    def test_a_shape_failing_the_grade_posts_nothing(self) -> None:
        """The control for the not-taken post: a coin trading 4.8M a day fails the size check,
        is recorded, and is neither bought nor posted."""
        rows = [(o, h, low, c, v * 5) for o, h, low, c, v in quiet_base()]
        _, room, got = room_scan(rows=rows)
        assert [s["off"] for s in room.signals] == [["size"]]
        assert got == []


def nfi_run(bar_spec: str = "5-MINUTE"):
    """`nfi_v2` on the walk its parity test reads, with a catcher on the alert topic."""
    import pandas as pd
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import USDT
    from nautilus_trader.model.data import BarType
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.objects import Money
    from nautilus_trader.persistence.wranglers import BarDataWrangler
    from test_rules_nfi import walk

    from till_infinity.strategies.nfi._nfi import STEP

    e = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    e.add_venue(
        venue=PAIR.id.venue, oms_type=OmsType.NETTING, account_type=AccountType.MARGIN,
        base_currency=USDT, starting_balances=[Money(10_000_000, USDT)],
    )  # fmt: skip
    e.add_instrument(PAIR)
    bar_type = BarType.from_str(f"{PAIR.id}-{bar_spec}-LAST-EXTERNAL")
    rows = walk()
    frame = pd.DataFrame(
        [r[1:] for r in rows],
        columns=["open", "high", "low", "close", "volume"],
        index=pd.to_datetime([r[0] + STEP for r in rows], unit="s", utc=True),
    )
    e.add_data(BarDataWrangler(bar_type, PAIR).process(frame))
    catcher = Catcher()
    e.add_actor(catcher)
    config = nfi_v2.NfiV2Config(
        instrument_id=PAIR.id, bar_type=bar_type, trade_size=Decimal("0.01"), risk=0.0
    )
    e.add_strategy(nfi_v2.NfiV2(config))
    e.run()
    return e, catcher.got


class TestNfiPublishes:
    def test_every_entry_posts_once_and_every_close_once(self) -> None:
        """Closes are matched to the round trips the orders made, price for price."""
        from test_rules_nfi import _trades

        e, got = nfi_run()
        buys = [o for o in e.cache.orders() if o.side == OrderSide.BUY]
        trips = _trades(e)
        entries = [p for p in got if p["fields"]["shape"] == topics.Signal.ENTRY]
        closes = [p for p in got if p["fields"]["shape"] == topics.Signal.CLOSE]
        assert len(buys) >= 5, "too few entries for the count to mean anything"
        assert len(entries) == len(buys)
        assert len(closes) == len(trips)
        for close, trip in zip(closes, trips, strict=True):
            rows = dict(map(tuple, close["signal"]["rows"]))
            fills = (trip["entry"].avg_px, trip["exit"].avg_px)
            assert (rows["Bought"], rows["Sold"]) == tuple(str(PAIR.make_price(p)) for p in fills)
        assert {p["signal"]["strategy"] for p in got} == {"NFI v2"}

    def test_a_desk_refused_at_start_posts_nothing(self) -> None:
        e, got = nfi_run("15-MINUTE")
        assert not e.cache.orders()
        assert got == []


# ---- routing: the Announcer, past the alert cap ----


class Sender:
    def __init__(self) -> None:
        self.seen: list[Any] = []

    async def __call__(self, message: Any, **_: Any) -> list[Delivery]:
        self.seen.append(message)
        return [Delivery("telegram[ops]", ok=True)]


@pytest.fixture
def clock() -> TestClock:
    c = TestClock()
    c.set_time(1_700_000_000_000_000_000)
    return c


def announcer(monkeypatch, clock, **env: str):
    for name in [k for k in os.environ if k.startswith("NOTIFY_")]:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    sender = Sender()
    monkeypatch.setattr("till_infinity.notifications.notify", sender)
    actor = Announcer(AnnouncerConfig(minimum_level=1))
    msgbus = TestComponentStubs.msgbus()
    actor.register_base(
        portfolio=TestComponentStubs.portfolio(),
        msgbus=msgbus,
        cache=TestComponentStubs.cache(),
        clock=clock,
    )
    actor.start()
    return actor, msgbus, sender


def entry(n: int = 0) -> dict:
    return _signal.entry(coin(f"C{n}USDT"), trade("scanner A"), LEGS, Rules(), btc=UP)


def level(n: int) -> dict:
    return topics.alert(shape="level", title=f"level {n}", level="warning", instrument=f"x{n}")


class TestRouting:
    def test_a_signal_goes_out_past_a_spent_alert_cap_as_its_html(self, monkeypatch, clock):
        """Prod's gates: a shape list without `signal`, an hourly cap, a warning floor. The
        cap's control: the second level call is refused; the signal after it is not."""
        _, bus, sender = announcer(
            monkeypatch, clock, NOTIFY_SHAPES="level", NOTIFY_MAX_PER_HOUR="1"
        )
        bus.publish(topic=topics.ALERTS, msg=level(1))
        bus.publish(topic=topics.ALERTS, msg=level(2))
        payload = entry()
        bus.publish(topic=topics.ALERTS, msg=payload)
        assert [m.title for m in sender.seen] == ["level 1", payload["title"]]
        message = sender.seen[1]
        assert message.html == render(payload["signal"])

    def test_telegram_sends_the_rendered_html_to_the_configured_chat(self, monkeypatch, clock):
        _, bus, sender = announcer(monkeypatch, clock)
        payload = entry()
        bus.publish(topic=topics.ALERTS, msg=payload)
        channel = Channel("telegram", "-100123")
        sent = TelegramNotifier(Settings(telegram_token="t", telegram_chats=(channel,)), channel)
        body = sent.payload(sender.seen[0])
        assert body["text"] == render(payload["signal"])
        assert (body["chat_id"], body["parse_mode"]) == ("-100123", "HTML")

    def test_past_the_hourly_limit_signals_are_held_and_sent_as_one_summary(
        self, monkeypatch, clock
    ):
        actor, bus, sender = announcer(monkeypatch, clock, NOTIFY_SIGNALS_PER_HOUR="2")
        for n in range(5):
            bus.publish(topic=topics.ALERTS, msg=entry(n))
        assert len(sender.seen) == 2
        assert actor._guard.coalesced == 3
        actor._say_tally()
        assert len(sender.seen) == 2, "the hour has no room yet"
        clock.set_time(clock.timestamp_ns() + 3_601 * 10**9)
        actor._say_tally()
        summary = sender.seen[2]
        assert summary.title == "⏳ 3 more signal(s), held by the hourly limit"
        assert [f"C{n}/USDT" in summary.html for n in range(5)] == [False, False, True, True, True]
        actor._say_tally()
        assert len(sender.seen) == 3, "a summary is sent once"

    def test_a_shape_switched_off_is_counted_and_the_other_still_goes(self, monkeypatch, clock):
        actor, bus, sender = announcer(monkeypatch, clock, NOTIFY_SIGNALS="entry")
        done = trade("scanner A", entry=0.0317, pnl=1.0, cost=30.0, risk=1.0, reason="STOP")
        bus.publish(topic=topics.ALERTS, msg=_signal.closed(ME, done))
        bus.publish(topic=topics.ALERTS, msg=entry())
        assert [m.title.split(" · ")[0] for m in sender.seen] == ["🟢 BUY"]
        assert actor.tally["dropped"] == 1
