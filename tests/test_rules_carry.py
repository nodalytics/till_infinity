"""`nfi/carry`: long spot against a short perp, driven through the production class on a
simulated margin venue holding a spot pair and its perpetual.

Each engine test is a pair of runs that differ in one input, so a hedge that never
fired, an unwind that always fired or a margin close that ignores its limit each fail
one side of the pair.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.enums import OrderSide, OrderType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.strategies._sweep import Sweeper, SweeperConfig
from till_infinity.strategies.nfi.carry import (
    DAY_NS,
    Carry,
    CarryConfig,
    Funding,
    buy_for,
    daily_mean,
    decide,
    hedge_for,
    margin_used,
    perp_of,
    round_trip,
    share,
)
from till_infinity.utils import topics

MID = 50_000.0
T0 = 1_700_000_000 * 10**9
H8 = 8 * 3600 * 10**9
SPOT = InstrumentId.from_str("BTCUSDT.BINANCE")
PERP = InstrumentId.from_str("BTCUSDT-PERP.BINANCE")


# ------------------------------------------------------------------ arithmetic


def test_the_perp_is_the_linear_book_of_the_same_bybit_pair():
    """A desk is configured on the spot symbol alone; the perp it shorts is derived."""
    spot = InstrumentId.from_str("SOLUSDT-SPOT.BYBIT")
    assert perp_of(spot) == InstrumentId.from_str("SOLUSDT-LINEAR.BYBIT")


def test_a_week_of_funding_is_a_daily_mean_and_a_short_history_is_unread():
    """Three stamps a day at 0.0001 is 0.0003 a day. A coin with two days of stamps has
    no week to average, and reading it as one would enter on a listing-day spike."""
    week = {T0 + i * H8: 0.0001 for i in range(21)}
    now = T0 + 20 * H8 + 1
    assert daily_mean(week, now, 7.0) == pytest.approx(0.0003)
    short = {T0 + i * H8: 0.0001 for i in range(6)}
    assert daily_mean(short, T0 + 5 * H8 + 1, 7.0) is None


def test_entry_needs_expected_funding_past_the_round_trip_and_the_margin():
    """The rule's one inequality, either side of it; at the boundary it stays out."""
    cost, edge = 0.0026, 0.0025
    assert decide(False, 0.0052, None, cost, edge, False) == "enter"
    assert decide(False, 0.0050, None, cost, edge, False) == "wait"
    assert decide(False, None, None, cost, edge, False) == "wait"


def test_a_held_carry_renews_while_it_clears_and_leaves_when_it_does_not_or_turns():
    """Renewing costs nothing, so a held carry stays at expiry while the entry test passes;
    a negative recent sum leaves early only when the turn exit is on (not None)."""
    cost, edge = 0.0026, 0.0025
    assert decide(True, 0.02, None, cost, edge, expired=False) == "hold"
    assert decide(True, 0.02, None, cost, edge, expired=True) == "renew"
    assert decide(True, 0.001, None, cost, edge, expired=True) == "exit"
    assert decide(True, 0.02, -0.0001, cost, edge, expired=False) == "exit"
    assert decide(True, 0.02, 0.0001, cost, edge, expired=False) == "hold"


def test_the_round_trip_is_four_fees_and_the_spot_spread():
    """Spot pays 0.1% each way, the resting perp 0.02%: 0.24% before the spread."""
    assert round_trip(0.001, 0.0002, 0.0001) == pytest.approx(0.0025)


def test_the_spot_buy_leaves_the_hedged_quantity_after_a_fee_taken_in_coin():
    """Bybit takes the spot buy's fee in the coin. Buying the perp's size would leave
    0.1% unhedged short; buying `buy_for` it leaves at least that size, and the perp
    hedges the holding floored to its own lot."""
    qty = Decimal("1.1")
    bought = buy_for(qty, 0.001, Decimal("0.001"))
    held = bought * (Decimal(1) - Decimal("0.001"))
    assert held >= qty
    assert held - qty < Decimal("0.002")
    assert hedge_for(held, Decimal("0.1")) == -qty


def test_funding_is_received_by_a_short_and_paid_by_a_long():
    """A short at positive funding receives rate times notional; the control, flat,
    receives nothing, and a long pays."""
    book = Funding()
    assert book.settle(0.0001, -2.0, 100.0) == pytest.approx(0.02)
    assert book.settle(0.0001, 0.0, 100.0) == 0.0
    assert book.settle(0.0001, 2.0, 100.0) == pytest.approx(-0.02)
    assert book.stamps == 3


def test_margin_used_reaches_half_at_a_quarter_rise_at_2x():
    """At 2x an isolated short's margin is half the notional, so a 25% rise eats half of it."""
    assert margin_used(100.0, 125.0, 2) == pytest.approx(0.5)
    assert margin_used(100.0, 90.0, 2) == 0.0


# ------------------------------------------------------------------ engine


def _quote(iid, ns, bid, ask):
    from nautilus_trader.model.data import QuoteTick
    from nautilus_trader.model.objects import Price, Quantity

    digits = 2 if iid == SPOT else 1
    return QuoteTick(
        instrument_id=iid,
        bid_price=Price(round(bid, digits), digits),
        ask_price=Price(round(ask, digits), digits),
        bid_size=Quantity.from_str("50.000000" if iid == SPOT else "50.000"),
        ask_size=Quantity.from_str("50.000000" if iid == SPOT else "50.000"),
        ts_event=ns,
        ts_init=ns,
    )


def _path(spot_mids, perp_mids, start, step_s=5):
    """One quote per leg every `step_s` seconds from `start` ns; spot two cents wide,
    the perp two ticks wide, so rounding never locks a book."""
    out = []
    for k, (s, p) in enumerate(zip(spot_mids, perp_mids, strict=True)):
        ns = start + k * step_s * 10**9
        out.append(_quote(SPOT, ns, s - 0.01, s + 0.01))
        out.append(_quote(PERP, ns + 1, p - 0.1, p + 0.1))
    return out


def _history(rate, days=7):
    """Settled stamps every 8 h for `days` before the run starts."""
    from nautilus_trader.model.data import FundingRateUpdate

    start = T0 - days * DAY_NS
    n = int(days * 3)
    return [
        FundingRateUpdate(PERP, Decimal(str(rate)), start + i * H8 + H8, start + i * H8 + H8)
        for i in range(n)
    ]


def _perp(max_quantity=None):
    from nautilus_trader.model.instruments import CryptoPerpetual
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    perp = TestInstrumentProvider.btcusdt_perp_binance()
    if max_quantity is None:
        return perp
    return CryptoPerpetual.from_dict(
        {**CryptoPerpetual.to_dict(perp), "max_quantity": max_quantity}
    )


def _run(strategy, data, history, perp=None, extra=()):
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import BTC, USDT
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
        starting_balances=[Money(1_000_000, USDT), Money(1, BTC)],
        book_type=BookType.L1_MBP,
    )
    engine.add_instrument(TestInstrumentProvider.btcusdt_binance())
    engine.add_instrument(perp or _perp())
    engine.add_data(data)
    engine.add_strategy(strategy)
    for other in extra:
        engine.add_strategy(other)
    strategy.on_historical_data(history)
    engine.run()
    return engine


def _config(**fields):
    base = {
        "instrument_id": SPOT,
        "perp_id": PERP,
        "equity_share": 0.01,
        "hold_days": 30.0,
        "min_edge": 0.0025,
        "check_seconds": 5.0,
        "history_seconds": 10**9,
        "hedge_wait_seconds": 10.0,
        "naked_seconds": 60.0,
        "entry_wait_seconds": 120.0,
    }
    return CarryConfig(**{**base, **fields})


def _held(engine, iid):
    return sum(
        (p.signed_decimal_qty() for p in engine.cache.positions_open(instrument_id=iid)),
        Decimal(0),
    )


def _drifting(n=60, start=T0):
    """Spot steps three cents down every quote, so a resting spot bid fills on the next
    one; the perp steps three ticks up, so a resting perp ask fills on the next one."""
    spot = [MID - 0.03 * k for k in range(n)]
    perp = [MID + 10 + 0.3 * k for k in range(n)]
    return _path(spot, perp, start)


def test_both_legs_fill_as_makers_and_the_book_ends_hedged():
    """Funding of 0.03% every 8 h expects 2.7% over 30 days against a 0.24% trip: the rule
    buys spot and shorts the perp, both post-only, and ends with net delta inside one perp
    lot. The control, at -0.01% funding, never sends an order."""
    rule = Carry(_config())
    engine = _run(rule, _drifting(), _history(0.0003))
    spot, perp = _held(engine, SPOT), _held(engine, PERP)
    assert spot > 0, rule.why
    assert perp < 0
    assert abs(spot + perp) < Decimal("0.001")
    filled = [o for o in engine.cache.orders() if o.filled_qty > 0]
    assert {o.order_type for o in filled} == {OrderType.LIMIT}
    assert rule.phase == "held"
    assert float(spot) * MID == pytest.approx(0.01 * 1_000_000, rel=0.01)

    control = Carry(_config())
    engine = _run(control, _drifting(), _history(-0.0001))
    assert not engine.cache.orders()


def test_an_unfilled_perp_hedge_crosses_after_the_wait():
    """The perp stands still, so its post-only ask never fills; after `hedge_wait_seconds`
    the rule cancels it and sells at market. With the wait longer than the run - the
    control - the spot stays unhedged and no market order goes out."""
    n = 40
    spot = [MID - 0.03 * k for k in range(n)]
    data = _path(spot, [MID + 10] * n, T0)
    rule = Carry(_config())
    engine = _run(rule, data, _history(0.0003))
    markets = [o for o in engine.cache.orders() if o.order_type == OrderType.MARKET]
    assert [o.instrument_id for o in markets] == [PERP]
    assert markets[0].side == OrderSide.SELL
    assert abs(_held(engine, SPOT) + _held(engine, PERP)) < Decimal("0.001")

    control = Carry(_config(hedge_wait_seconds=10_000.0, naked_seconds=10_000.0))
    engine = _run(control, data, _history(0.0003))
    assert not [o for o in engine.cache.orders() if o.order_type == OrderType.MARKET]
    assert _held(engine, SPOT) > 0
    assert _held(engine, PERP) == 0


def test_a_spot_fill_the_perp_cannot_hedge_is_sold_within_the_naked_limit():
    """The risk engine denies every perp order (a maximum size under the hedge), as a venue
    that has stopped taking the short would. The rule must sell the spot it bought within
    `naked_seconds`, ending flat. The control has no maximum and ends hedged and holding."""
    rule = Carry(_config())
    engine = _run(rule, _drifting(80), _history(0.0003), perp=_perp("0.001"))
    assert rule.counts["naked_unwind"] == 1
    assert _held(engine, PERP) == 0
    assert _held(engine, SPOT) == 0
    sells = [
        o
        for o in engine.cache.orders()
        if o.instrument_id == SPOT and o.side == OrderSide.SELL and o.filled_qty > 0
    ]
    assert sells
    assert sells[0].order_type == OrderType.MARKET
    last_buy = max(
        o.ts_last
        for o in engine.cache.orders()
        if o.instrument_id == SPOT and o.side == OrderSide.BUY and o.filled_qty > 0
    )
    assert sells[0].ts_last - last_buy <= (60 + 2 * 5) * 10**9

    control = Carry(_config())
    engine = _run(control, _drifting(80), _history(0.0003))
    assert control.counts["naked_unwind"] == 0
    assert _held(engine, SPOT) > 0


def _rally(rise, n_entry=40, n_after=20):
    """Enter on the drifting path, then the perp and spot rise `rise` together."""
    spot = [MID - 0.03 * k for k in range(n_entry)]
    perp = [MID + 10 + 0.3 * k for k in range(n_entry)]
    top_s, top_p = spot[-1] * (1 + rise), perp[-1] * (1 + rise)
    spot += [top_s] * n_after
    perp += [top_p] * n_after
    return _path(spot, perp, T0)


def test_the_margin_limit_closes_both_legs_at_market():
    """At 2x with a 50% limit, a 30% rise has eaten 60% of the short's margin: both legs
    close at market and the book ends flat. The control, a 20% rise (40%), stays held."""
    rule = Carry(_config(leverage=2, margin_limit=0.5))
    engine = _run(rule, _rally(0.30), _history(0.0003))
    assert rule.counts["margin_close"] == 1
    assert _held(engine, SPOT) == 0
    assert _held(engine, PERP) == 0

    control = Carry(_config(leverage=2, margin_limit=0.5))
    engine = _run(control, _rally(0.20), _history(0.0003))
    assert control.counts["margin_close"] == 0
    assert _held(engine, PERP) < 0


def _stamp(ns, rate, next_ns):
    from nautilus_trader.model.data import FundingRateUpdate

    return FundingRateUpdate(
        PERP, Decimal(str(rate)), ns, ns, interval=480, next_funding_ns=next_ns
    )


def test_funding_accrues_on_the_short_when_a_stamp_passes():
    """Once hedged, a stamp at 0.03% passes: the short receives 0.03% of its notional, and
    the count says one stamp. The control passes the same stamp before any entry, when the
    perp is flat, and accrues nothing."""
    data = _drifting(60)
    stamp_at = T0 + 59 * 5 * 10**9
    rule = Carry(_config())
    late = [
        _stamp(T0 + 50 * 5 * 10**9, 0.0003, stamp_at),
        _stamp(stamp_at + 2, 0.0002, stamp_at + H8),
    ]
    engine = _run(rule, [*data, *late], _history(0.0003))
    perp = float(_held(engine, PERP))
    assert perp < 0
    assert rule.funding.stamps == 1
    assert rule.funding.received == pytest.approx(-perp * MID * 0.0003, rel=0.01)

    control = Carry(_config())
    early = [_stamp(T0 + 1, 0.0003, T0 + 3), _stamp(T0 + 4, 0.0002, T0 + H8)]
    _run(control, [*data, *early], _history(0.0003))
    assert control.funding.received == 0.0


def test_a_spot_entry_unfilled_past_its_wait_goes_at_market_and_is_hedged():
    """Both books stand still, so nothing resting fills. After `entry_wait_seconds` the spot
    goes at market and the perp follows it at market, ending hedged. The control waits
    longer than the run: no market order, nothing held."""
    n = 60
    data = _path([MID] * n, [MID + 10] * n, T0)
    rule = Carry(_config(entry_wait_seconds=60.0))
    engine = _run(rule, data, _history(0.0003))
    markets = [o for o in engine.cache.orders() if o.order_type == OrderType.MARKET]
    assert {o.instrument_id for o in markets} == {SPOT, PERP}
    assert _held(engine, SPOT) > 0
    assert abs(_held(engine, SPOT) + _held(engine, PERP)) < Decimal("0.001")
    assert rule.phase == "held"

    control = Carry(_config(entry_wait_seconds=10_000.0))
    engine = _run(control, data, _history(0.0003))
    assert not [o for o in engine.cache.orders() if o.order_type == OrderType.MARKET]
    assert _held(engine, SPOT) == 0


def test_an_overdue_spot_entry_the_perp_cannot_hedge_is_still_unwound():
    """Still books, so the spot goes at market after `entry_wait_seconds`, which runs the rest
    of the entry urgent; the perp's orders are all denied. The urgent entry must not suppress
    the naked unwind: the spot ends flat. The control, perp accepted, ends hedged."""
    n = 60
    data = _path([MID] * n, [MID + 10] * n, T0)
    rule = Carry(_config(entry_wait_seconds=30.0))
    engine = _run(rule, data, _history(0.0003), perp=_perp("0.001"))
    assert rule.counts["spot_overdue"] == 1
    assert rule.counts["naked_unwind"] == 1
    assert _held(engine, SPOT) == 0
    assert _held(engine, PERP) == 0

    control = Carry(_config(entry_wait_seconds=30.0))
    engine = _run(control, data, _history(0.0003))
    assert control.counts["naked_unwind"] == 0
    assert _held(engine, SPOT) > 0
    assert abs(_held(engine, SPOT) + _held(engine, PERP)) < Decimal("0.001")


@pytest.mark.parametrize(
    ("said", "want"), [("0.001", 0.001), ("", 0.01), ("2", 0.01), ("x", 0.01), ("0", 0.01)]
)
def test_the_deployed_share_comes_from_the_environment_within_bounds(monkeypatch, said, want):
    """A desk is built with the config's defaults, so production sets the size through
    `TRADING_CARRY_EQUITY_SHARE`; anything outside (0, 1] falls back rather than sizing
    a coin at the whole balance or at nothing."""
    monkeypatch.setenv("TRADING_CARRY_EQUITY_SHARE", said)
    assert share(0.01) == want


def test_the_environment_share_sizes_the_entry(monkeypatch):
    """Through the production class: 0.1% of 1,000,000 USDT at 50,000 is 0.02 BTC on each
    leg. The control, unset, holds ten times that."""
    monkeypatch.setenv("TRADING_CARRY_EQUITY_SHARE", "0.001")
    rule = Carry(_config())
    engine = _run(rule, _drifting(), _history(0.0003))
    assert _held(engine, PERP) == Decimal("-0.020")
    monkeypatch.delenv("TRADING_CARRY_EQUITY_SHARE")
    control = Carry(_config())
    engine = _run(control, _drifting(), _history(0.0003))
    assert _held(engine, PERP) == Decimal("-0.200")


class _Asker(Strategy):
    """Publishes the basket's close request for every open position at `at_ns`."""

    def __init__(self, at_ns: int) -> None:
        super().__init__(StrategyConfig(strategy_id="Asker-1"))
        self.at_ns = at_ns

    def on_start(self) -> None:
        self.clock.set_time_alert_ns("ask", self.at_ns, self._ask)

    def _ask(self, _event) -> None:
        for position in self.cache.positions_open():
            topics.publish(self, topics.COMMANDS, {
                "shape": "basket.close", "gate": "basket", "why": "the open book is down",
                "position_id": str(position.id),
            })  # fmt: skip


def _swept(ask: bool, **fields):
    rule = Carry(_config(**fields))
    sweeper = Sweeper(SweeperConfig(order_id_tag="BOOK", orphans=False, cooldown_minutes=0))
    extra = (sweeper, _Asker(T0 + 300 * 10**9)) if ask else (sweeper,)
    engine = _run(rule, _drifting(200), _history(0.0003), extra=extra)
    return rule, engine


def test_a_pair_closed_by_the_book_is_not_reopened_inside_the_retry_wait():
    """On 2026-12-27 the sweeper closed FOGO's and RECALL's pairs four times each, and carry
    re-entered every time, paying ~0.35% a round trip. After the close it stays out."""
    rule, engine = _swept(ask=True)
    assert rule.counts["closed_by_book"] >= 1
    assert rule.counts["entries"] == 1
    assert rule.phase == "flat", "not left reading held on an empty book"
    assert _held(engine, SPOT) == 0
    assert _held(engine, PERP) == 0


def test_the_control_with_no_close_the_pair_is_held():
    rule, engine = _swept(ask=False)
    assert rule.counts["closed_by_book"] == 0
    assert rule.counts["entries"] == 1
    assert _held(engine, PERP) < 0


def test_once_the_retry_wait_has_passed_the_pair_may_enter_again():
    """The wait is what keeps it out: at 100s, inside the run, the rule enters again."""
    rule, engine = _swept(ask=True, retry_seconds=100.0)
    assert rule.counts["entries"] == 2
    assert _held(engine, PERP) < 0
