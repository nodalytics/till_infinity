"""`orderbook_imbalance`: the trigger, its mirror, the spot refusal, the exits and the restart.

The rule takes the thin side of a lopsided touch with a fill-or-kill, rests a stop at once and
leaves on a timer. Each engine test runs a control that must trade where the case must not, or
the reverse, so a rule that never fires cannot pass.
"""

from __future__ import annotations

import itertools
import random

import pytest
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import BTC, USDT
from nautilus_trader.model.enums import (
    AccountType,
    BookType,
    OmsType,
    OrderSide,
    OrderType,
    TimeInForce,
)
from nautilus_trader.model.objects import Money
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.data import TestDataStubs

from till_infinity.strategies.nfi.orderbook_imbalance import (
    RETRY_MAX_SECONDS,
    Held,
    OrderBookImbalance,
    OrderBookImbalanceConfig,
    Top,
    fresh,
    leave,
    mirrored,
    rest,
    retry_wait,
    signal,
)

SPOT = TestInstrumentProvider.btcusdt_binance()
PERP = TestInstrumentProvider.btcusdt_perp_binance()
T0 = 1_700_000_000
MID = 50_000.0
HEAVY = (2.0, 0.1)
LIGHT = (0.1, 2.0)
EVEN = (1.0, 1.0)

# ------------------------------------------------------------------ the pure functions


def test_heavy_bids_buy_heavy_asks_sell_and_an_even_book_does_nothing():
    """The original's trigger: smaller over larger under the ratio, on the side that is heavy."""
    assert signal({"V": Top(99.0, 100.0, 10.0, 1.0)}, 0.2, 0.0) == 1
    assert signal({"V": Top(99.0, 100.0, 1.0, 10.0)}, 0.2, 0.0) == -1
    assert signal({"V": Top(99.0, 100.0, 10.0, 5.0)}, 0.2, 0.0) == 0
    assert signal({}, 0.2, 0.0) == 0


def test_the_heavy_side_must_carry_the_minimum_notional():
    """The floor is in quote currency, so it means the same thing on every coin. Control:
    the same book clears a floor just under its heavy side's notional (10 x 99 = 990)."""
    book = {"V": Top(99.0, 100.0, 10.0, 1.0)}
    assert signal(book, 0.2, 991.0) == 0
    assert signal(book, 0.2, 989.0) == 1


def test_the_short_is_the_long_on_the_mirrored_book():
    """One code path for both sides: any asymmetry would show as a book whose mirror does
    not flip the sign. 2,000 random tops, a third of them heavy one way or the other."""
    rng = random.Random(7)
    fired = 0
    for _ in range(2_000):
        bid = rng.uniform(1.0, 100.0)
        top = Top(bid, bid + rng.uniform(0.01, 1.0), rng.uniform(0.1, 9.0), rng.uniform(0.1, 9.0))
        s = signal({"V": top}, 0.3, 0.0)
        assert signal({"V": mirrored(top)}, 0.3, 0.0) == -s
        fired += s != 0
    assert fired > 300, "too few tops fired for the mirror to have been exercised"


def test_every_book_must_agree_or_the_rule_waits():
    """A set of books votes as one: one dissenting book is no signal, which is what lets a
    second venue veto. A single book is a set of one."""
    heavy, even = Top(99.0, 100.0, 10.0, 1.0), Top(99.0, 100.0, 5.0, 5.0)
    assert signal({"A": heavy, "B": heavy}, 0.2, 0.0) == 1
    assert signal({"A": heavy, "B": even}, 0.2, 0.0) == 0


def test_an_old_book_is_absent_and_the_rule_rests_without_it():
    """Age makes a book absent, never zero-sized; a needed book that is absent rests the rule.
    Control: the same book inside the age limit is kept and the rule does not rest."""
    books = {"A": Top(99.0, 100.0, 10.0, 1.0, ts_ns=1_000)}
    assert fresh(books, 3_000, 1_000) == {}
    assert rest(fresh(books, 3_000, 1_000), ("A",))
    assert fresh(books, 1_500, 1_000) == books
    assert not rest(fresh(books, 1_500, 1_000), ("A",))
    assert fresh(books, 10**12, 0) == books


def test_the_exit_reads_the_opposite_signal_only():
    asks_heavy = {"V": Top(99.0, 100.0, 1.0, 10.0)}
    assert leave(asks_heavy, 1, 0.2, 0.0)
    assert not leave(asks_heavy, -1, 0.2, 0.0)
    assert not leave(asks_heavy, 0, 0.2, 0.0)


def test_a_ratio_outside_zero_to_one_is_refused():
    config = OrderBookImbalanceConfig(instrument_id=SPOT.id, trigger_imbalance_ratio=1.5)
    with pytest.raises(ValueError, match="trigger_imbalance_ratio"):
        OrderBookImbalance(config)


# ------------------------------------------------------------------ the engine


def _book(inst, s: float, sizes: tuple[float, float]):
    ts = int((T0 + s) * 1_000_000_000)
    tick = float(inst.price_increment)
    return TestDataStubs.order_book_snapshot(
        inst,
        bid_price=MID - tick,
        ask_price=MID + tick,
        bid_size=sizes[0],
        ask_size=sizes[1],
        bid_levels=1,
        ask_levels=1,
        ts_event=ts,
        ts_init=ts,
    )


def _run(inst, account, path, strategy, latency_s: float = 0.0):
    from nautilus_trader.backtest.models import LatencyModel

    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    engine.add_venue(
        venue=inst.id.venue,
        oms_type=OmsType.NETTING,
        account_type=account,
        base_currency=None,
        starting_balances=[Money(1_000_000, USDT), Money(10, BTC)]
        if account == AccountType.CASH
        # USDT alone off spot, as a Bybit unified account reports it: no USD to read.
        else [Money(1_000_000, USDT)],
        book_type=BookType.L2_MBP,
        latency_model=LatencyModel(int(latency_s * 1e9)) if latency_s else None,
    )
    engine.add_instrument(inst)
    engine.add_data([_book(inst, s, sizes) for s, sizes in enumerate(path)])
    engine.add_strategy(strategy)
    engine.run()
    return engine


def _rule(inst, **fields):
    base = {
        "instrument_id": inst.id,
        "hold_seconds": 3.0,
        "stop_bps": 30.0,
        "exit_on_opposite": False,
        "min_seconds_between_triggers": 1.0,
    }
    return OrderBookImbalance(OrderBookImbalanceConfig(**{**base, **fields}))


def _orders(engine, *, kind=None, side=None):
    return [
        o
        for o in engine.cache.orders()
        if (kind is None or o.order_type == kind) and (side is None or o.side == side)
    ]


def test_thin_asks_on_spot_buy_the_touch_fill_or_kill_and_rest_a_node_held_stop():
    """The long: a FOK buy at the ask, then a reduce-only sell stop 30 bp under the fill that
    this node holds, as spot venues refuse a resting stop. Control: an even book trades nothing."""
    rule = _rule(SPOT)
    engine = _run(SPOT, AccountType.CASH, [EVEN, EVEN, HEAVY] + [HEAVY] * 2, rule)
    entries = _orders(engine, kind=OrderType.LIMIT, side=OrderSide.BUY)
    assert len(entries) == 1
    assert entries[0].time_in_force == TimeInForce.FOK
    assert entries[0].is_closed
    assert entries[0].filled_qty.as_double() > 0
    stops = _orders(engine, kind=OrderType.STOP_MARKET)
    assert len(stops) == 1
    assert stops[0].is_reduce_only
    assert stops[0].side == OrderSide.SELL
    fill = float(entries[0].avg_px)
    assert float(stops[0].trigger_price) == pytest.approx(fill * (1 - 0.003), abs=0.01)
    assert stops[0].emulation_trigger.name != "NO_TRIGGER"

    control = _run(SPOT, AccountType.CASH, [EVEN] * 5, _rule(SPOT))
    assert _orders(control) == []


def test_the_time_stop_closes_the_position_and_cancels_its_stop():
    """Held `hold_seconds` and no longer: the timer sells, and the node-held stop goes with it.
    Control: a hold longer than the run leaves the position open."""
    path = [EVEN, HEAVY] + [HEAVY] * 8
    engine = _run(SPOT, AccountType.CASH, path, _rule(SPOT, hold_seconds=3.0))
    assert engine.cache.positions_open() == []
    assert len(engine.cache.positions_closed()) == 1
    stops = _orders(engine, kind=OrderType.STOP_MARKET)
    assert all(not o.is_open and not o.is_emulated for o in stops)

    kept = _run(SPOT, AccountType.CASH, path, _rule(SPOT, hold_seconds=60.0))
    assert len(kept.cache.positions_open()) == 1


def test_an_entry_is_the_signal_turning_on_not_the_signal_holding():
    """Ten seconds of heavy bids are one trigger, so after the time stop the rule does not buy
    again on the same state. Control: the state switching off and on again re-enters."""
    held = _run(SPOT, AccountType.CASH, [EVEN] + [HEAVY] * 10, _rule(SPOT, hold_seconds=2.0))
    assert len(_orders(held, kind=OrderType.LIMIT)) == 1

    path = [EVEN, HEAVY, HEAVY, HEAVY, EVEN, HEAVY, HEAVY, HEAVY, EVEN]
    flips = _run(SPOT, AccountType.CASH, path, _rule(SPOT, hold_seconds=2.0))
    assert len(_orders(flips, kind=OrderType.LIMIT)) == 2


def test_thin_bids_on_spot_sell_nothing_and_on_a_perp_sell_short_with_a_stop_above():
    """Spot is long only, so the short trigger submits nothing there. On a perp the same book
    sells at the bid, and the stop is a reduce-only buy above the fill, held by this node
    unless `stop_on_venue` gives it to the venue."""
    spot = _run(SPOT, AccountType.CASH, [EVEN, LIGHT, LIGHT], _rule(SPOT))
    assert _orders(spot) == []

    perp = _run(PERP, AccountType.MARGIN, [EVEN, LIGHT, LIGHT], _rule(PERP))
    entries = _orders(perp, kind=OrderType.LIMIT, side=OrderSide.SELL)
    assert len(entries) == 1
    assert entries[0].filled_qty.as_double() > 0
    stops = _orders(perp, kind=OrderType.STOP_MARKET)
    assert len(stops) == 1
    assert stops[0].side == OrderSide.BUY
    assert stops[0].is_reduce_only
    assert float(stops[0].trigger_price) > float(entries[0].avg_px)
    assert stops[0].emulation_trigger.name != "NO_TRIGGER"

    venue = _run(PERP, AccountType.MARGIN, [EVEN, LIGHT, LIGHT], _rule(PERP, stop_on_venue=True))
    (stop,) = _orders(venue, kind=OrderType.STOP_MARKET)
    assert stop.emulation_trigger.name == "NO_TRIGGER"


def _perp_notional(monkeypatch, share=None, **fields):
    if share is not None:
        monkeypatch.setenv("TRADING_PERP_MAX_ENTRY_SHARE", str(share))
    rule = _rule(PERP, allocation=0.01, **fields)
    engine = _run(PERP, AccountType.MARGIN, [EVEN, (50.0, 1.0), (50.0, 1.0)], rule)
    (entry,) = _orders(engine, kind=OrderType.LIMIT)
    return entry.quantity.as_double() * float(entry.price)


def test_a_perp_entry_holds_a_tenth_of_its_allocation_by_default(monkeypatch):
    """1% risk on a 30 bp stop asks for 3.3x the allocation (10,000 here) in notional; one
    entry holds 10% of it. Control: a share of 1 lets the entry reach 1x, where the leverage
    cap binds, and a leverage of 0.05 binds under the share."""
    allocated = 1_000_000 * 0.01
    # A 0.001 lot at 50,000 floors each notional by up to 50.
    assert _perp_notional(monkeypatch) == pytest.approx(0.10 * allocated, abs=50)
    assert _perp_notional(monkeypatch, share=1.0) == pytest.approx(allocated, abs=50)
    assert _perp_notional(monkeypatch, max_leverage=0.05) == pytest.approx(0.05 * allocated, abs=50)


def test_the_leverage_cap_counts_every_position_open_on_the_venue():
    """Two coins at once: with room for 0.15x, the first takes its 0.10x and the second only
    what is left. Control: alone, the second coin takes its full 0.10x."""
    eth = TestInstrumentProvider.ethusdt_perp_binance()

    def run(instruments):
        engine = BacktestEngine(
            BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
        )
        engine.add_venue(
            venue=PERP.id.venue,
            oms_type=OmsType.NETTING,
            account_type=AccountType.MARGIN,
            base_currency=None,
            starting_balances=[Money(1_000_000, USDT)],
            book_type=BookType.L2_MBP,
        )
        for k, inst in enumerate(instruments):
            engine.add_instrument(inst)
            path = [EVEN] * (1 + 2 * k) + [(500.0, 1.0)] * 4
            engine.add_data([_book(inst, s, sizes) for s, sizes in enumerate(path)])
            config = OrderBookImbalanceConfig(
                instrument_id=inst.id,
                allocation=0.01,
                max_leverage=0.15,
                hold_seconds=60.0,
                order_id_tag=str(k),
            )
            engine.add_strategy(OrderBookImbalance(config))
        engine.run()
        return {
            o.instrument_id: o.quantity.as_double() * float(o.price)
            for o in _orders(engine, kind=OrderType.LIMIT)
        }

    # ETH's 0.001 lot at 50,000 floors a notional by up to 50.
    both = run([PERP, eth])
    assert both[PERP.id] == pytest.approx(1_000, abs=50)
    assert both[eth.id] == pytest.approx(500, abs=50)
    alone = run([eth])
    assert alone[eth.id] == pytest.approx(1_000, abs=50)


class Restarted(OrderBookImbalance):
    """Forgets its state and its timers a book after the fill, as a restart does, then adopts."""

    def __init__(self, config, cancel_stop: bool) -> None:
        super().__init__(config)
        self.cancel_stop = cancel_stop
        self.before = self.after = None

    def on_order_book_deltas(self, deltas) -> None:
        if self.held.position_id is not None and self.before is None:
            self.before, self.held = self.held, Held()
            if self.cancel_stop:
                self.cancel_order(self.cache.order(self.before.stop_id))
            return
        if self.before is not None and self.after is None:
            for name in self.clock.timer_names:
                self.clock.cancel_timer(name)
            self.held = Held()
            self.adopt()
            self.after = self.held
            return
        super().on_order_book_deltas(deltas)


@pytest.mark.parametrize(
    ("inst", "account"), [(SPOT, AccountType.CASH), (PERP, AccountType.MARGIN)]
)
def test_a_restart_adopts_the_position_with_the_stop_it_already_has(inst, account):
    """The adopted desk names the same position and the same working stop, and places no
    second one; its timer still closes the trade."""
    rule = Restarted(OrderBookImbalanceConfig(instrument_id=inst.id, hold_seconds=3.0), False)
    engine = _run(inst, account, [EVEN, HEAVY] + [HEAVY] * 6, rule)
    assert rule.after.position_id == rule.before.position_id
    assert rule.after.stop_id == rule.before.stop_id
    assert len(_orders(engine, kind=OrderType.STOP_MARKET)) == 1
    assert engine.cache.positions_open() == []


def test_a_restart_that_finds_no_stop_places_one():
    """A position adopted bare gets a new stop at once. Control: the case above places none."""
    rule = Restarted(OrderBookImbalanceConfig(instrument_id=PERP.id, hold_seconds=60.0), True)
    engine = _run(PERP, AccountType.MARGIN, [EVEN, HEAVY] + [HEAVY] * 4, rule)
    assert rule.after.stop_id is not None
    assert rule.after.stop_id != rule.before.stop_id
    working = [o for o in _orders(engine, kind=OrderType.STOP_MARKET) if not o.is_closed]
    assert [o.client_order_id for o in working] == [rule.after.stop_id]


def test_a_second_trigger_while_the_entry_is_in_flight_sends_nothing():
    """An entry still SUBMITTED counts as entering. With five seconds of venue latency the
    long FOK is unanswered when the asks turn heavy, and no short goes out beside it.
    Control: with no latency the long fills and times out first, and the short then enters."""
    path = [EVEN, HEAVY, EVEN, EVEN, LIGHT] + [EVEN] * 8
    slow = _run(PERP, AccountType.MARGIN, path, _rule(PERP, hold_seconds=1.0), latency_s=5.0)
    assert len(_orders(slow, kind=OrderType.LIMIT)) == 1

    fast = _run(PERP, AccountType.MARGIN, path, _rule(PERP, hold_seconds=1.0))
    assert [o.side for o in _orders(fast, kind=OrderType.LIMIT)] == [OrderSide.BUY, OrderSide.SELL]


class FailingClose(OrderBookImbalance):
    """The first close fails, by `mode`; every later one is the production close. Records
    whether the position kept a working stop while the failed close was being retried."""

    def __init__(self, config, mode: str) -> None:
        super().__init__(config)
        self.mode = mode
        self.failed = False
        self.guarded_after_failure: list[bool] = []

    def on_order_book_deltas(self, deltas) -> None:
        if self.failed and self._position() is not None:
            stop = self.cache.order(self.held.stop_id) if self.held.stop_id else None
            self.guarded_after_failure.append(stop is not None and not stop.is_closed)
        super().on_order_book_deltas(deltas)


def _failing(mode, monkeypatch):
    from till_infinity.strategies.nfi import orderbook_imbalance as module

    real = module.close
    rule = FailingClose(OrderBookImbalanceConfig(instrument_id=PERP.id, hold_seconds=2.0), mode)

    def close(strategy, position, tags=None):
        if rule.failed:
            return real(strategy, position, tags=tags)
        rule.failed = True
        if mode == "unsellable":
            return False
        if mode == "bare":
            strategy.cancel_order(strategy.cache.order(strategy.held.stop_id))
        # A reduce-only order that would grow the position: the risk engine denies it.
        wrong = OrderSide.BUY if position.is_long else OrderSide.SELL
        order = strategy.order_factory.market(
            position.instrument_id, wrong, position.quantity, reduce_only=True, tags=tags
        )
        strategy.submit_order(order, position_id=position.id)
        return True

    monkeypatch.setattr(module, "close", close)
    engine = _run(PERP, AccountType.MARGIN, [EVEN, HEAVY] + [HEAVY] * 8, rule)
    return engine, rule


@pytest.mark.parametrize("mode", ["denied", "unsellable", "bare"])
def test_a_failed_close_keeps_the_stop_working_and_retries(mode, monkeypatch):
    """A denied close, or one with nothing to sell, leaves the position with a working stop
    and tries again; `bare` loses the stop first, so the retry must place one. The run ends
    flat. Control: `test_a_close_that_works_is_not_retried`."""
    engine, rule = _failing(mode, monkeypatch)
    assert rule.failed
    assert rule.counts["retries"] >= 1
    assert rule.guarded_after_failure
    assert all(rule.guarded_after_failure)
    assert engine.cache.positions_open() == []
    assert not [o for o in _orders(engine, kind=OrderType.STOP_MARKET) if not o.is_closed]


def test_a_close_that_works_is_not_retried():
    rule = _rule(PERP, hold_seconds=2.0)
    engine = _run(PERP, AccountType.MARGIN, [EVEN, HEAVY] + [HEAVY] * 8, rule)
    assert rule.counts["retries"] == 0
    assert engine.cache.positions_open() == []


def test_a_stop_that_could_not_be_placed_at_the_fill_is_placed_on_a_later_book(monkeypatch):
    """On Bybit spot the bought coin can reach the wallet after the fill, so the first stop
    finds nothing sellable. The next book while held places it. Control: no delay, no gap."""
    from till_infinity.strategies.nfi import orderbook_imbalance as module

    real, calls = module.exit_quantity, []

    def late(strategy, position):
        calls.append(1)
        return None if len(calls) <= 2 else real(strategy, position)

    monkeypatch.setattr(module, "exit_quantity", late)
    rule = _rule(SPOT, hold_seconds=60.0)
    engine = _run(SPOT, AccountType.CASH, [EVEN, HEAVY] + [HEAVY] * 4, rule)
    stops = _orders(engine, kind=OrderType.STOP_MARKET)
    assert len(stops) == 1
    assert not stops[0].is_closed
    assert rule.held.unprotected == 2

    monkeypatch.setattr(module, "exit_quantity", real)
    prompt = _rule(SPOT, hold_seconds=60.0)
    engine = _run(SPOT, AccountType.CASH, [EVEN, HEAVY] + [HEAVY] * 4, prompt)
    assert len(_orders(engine, kind=OrderType.STOP_MARKET)) == 1
    assert prompt.held.unprotected == 0


class Stray(OrderBookImbalance):
    """Leaves a second stop beside the one it holds, as one whose acknowledgement never parsed
    does: the venue has it, the desk does not know it is working."""

    def on_position_opened(self, event) -> None:
        super().on_position_opened(event)
        position = self.cache.position(event.position_id)
        self._protect(position, self.held.side, float(event.avg_px_open))


@pytest.mark.parametrize(
    ("inst", "account"), [(SPOT, AccountType.CASH), (PERP, AccountType.MARGIN)]
)
def test_a_closed_position_leaves_none_of_its_stops_behind(inst, account):
    """Every stop of the desk is cancelled when its position closes, not only the one it
    holds: on the linear demo eighteen reduce-only stops outlived their positions and would
    have closed later ones. Control: two stops were working before the close."""
    rule = Stray(OrderBookImbalanceConfig(instrument_id=inst.id, hold_seconds=2.0))
    engine = _run(inst, account, [EVEN, HEAVY] + [HEAVY] * 5, rule)
    stops = _orders(engine, kind=OrderType.STOP_MARKET)
    assert len(stops) == 2
    assert engine.cache.positions_open() == []
    assert [o for o in stops if not o.is_closed] == []


def test_a_close_that_keeps_failing_backs_off_to_once_a_minute(monkeypatch):
    """A position the venue no longer holds is refused every time it is closed; the retries
    double from 1 s to 60 s instead of hammering the venue each second. Control: the first
    two retries are 1 s and 2 s apart."""
    from till_infinity.strategies.nfi import orderbook_imbalance as module

    times: list[int] = []

    def never(strategy, position, tags=None):
        times.append(strategy.clock.timestamp_ns())
        return False

    monkeypatch.setattr(module, "close", never)
    rule = _rule(PERP, hold_seconds=1.0)
    _run(PERP, AccountType.MARGIN, [EVEN, HEAVY] + [HEAVY] * 300, rule)
    gaps = [round((b - a) / 1e9) for a, b in itertools.pairwise(times)]
    assert gaps[:2] == [1, 2]
    assert max(gaps) == 60
    assert len(times) < 15


def test_a_close_that_leaves_part_of_the_position_closes_the_rest(monkeypatch):
    """The first close sells half; the desk retries until flat, with its stop working
    meanwhile. Control: a close that works is not retried."""
    from till_infinity.strategies.nfi import orderbook_imbalance as module

    real, calls = module.close, []

    def half(strategy, position, tags=None):
        calls.append(position.quantity.as_double())
        if len(calls) > 1:
            return real(strategy, position, tags=tags)
        qty = strategy.instrument.make_qty(position.quantity.as_double() / 2, round_down=True)
        order = strategy.order_factory.market(
            position.instrument_id, OrderSide.SELL, qty, reduce_only=True, tags=tags
        )
        strategy.submit_order(order, position_id=position.id)
        return True

    monkeypatch.setattr(module, "close", half)
    rule = _rule(PERP, hold_seconds=2.0)
    engine = _run(PERP, AccountType.MARGIN, [EVEN, HEAVY] + [HEAVY] * 8, rule)
    assert len(calls) == 2
    assert calls[1] == pytest.approx(calls[0] / 2, rel=0.05)
    assert rule.counts["retries"] == 1
    assert engine.cache.positions_open() == []


def test_the_retry_wait_doubles_to_a_minute_and_stays_there():
    """No failure count makes the wait grow past a minute or raise; 2.0 ** 1100 overflows a
    float, which an unclamped exponent reaches. Control: the first waits double."""
    assert [retry_wait(n) for n in (1, 2, 3)] == [1.0, 2.0, 4.0]
    assert retry_wait(100) == RETRY_MAX_SECONDS
    assert retry_wait(10_000) == RETRY_MAX_SECONDS


def test_the_opposite_exit_waits_out_the_backoff_too(monkeypatch):
    """With `exit_on_opposite`, every book where the asks stay heavy would send a close; after
    a failure it waits like the timer does. Control: the same path without the opposite exit
    sends only the timer's closes, so any surplus here would be the opposite branch."""
    from till_infinity.strategies.nfi import orderbook_imbalance as module

    def count(opposite):
        times: list[int] = []

        def never(strategy, position, tags=None):
            times.append(strategy.clock.timestamp_ns())
            return False

        monkeypatch.setattr(module, "close", never)
        rule = _rule(PERP, hold_seconds=1.0, exit_on_opposite=opposite)
        # Ten books a second for 30 s after the fill, every one of them asks-heavy.
        path = [EVEN, HEAVY] + [LIGHT] * 30
        engine = BacktestEngine(
            BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
        )
        engine.add_venue(
            venue=PERP.id.venue,
            oms_type=OmsType.NETTING,
            account_type=AccountType.MARGIN,
            base_currency=None,
            starting_balances=[Money(1_000_000, USDT)],
            book_type=BookType.L2_MBP,
        )
        engine.add_instrument(PERP)
        data = [
            _book(PERP, s / 10, sizes) for s, sizes in enumerate(x for x in path for _ in range(10))
        ]
        engine.add_data(data)
        engine.add_strategy(rule)
        engine.run()
        return times

    timer_only, both = count(False), count(True)
    assert 3 <= len(timer_only) <= 6
    assert len(both) <= len(timer_only) + 1


def test_the_opposite_imbalance_closes_the_trade_before_its_timer():
    """Held long, the asks turn heavy and the desk leaves on that book, well inside a 60 s
    hold. Control: with the exit off the same path leaves the position open."""
    path = [EVEN, HEAVY, EVEN, LIGHT, EVEN, EVEN]
    rule = _rule(PERP, hold_seconds=60.0, exit_on_opposite=True)
    engine = _run(PERP, AccountType.MARGIN, path, rule)
    assert rule.counts["opposite"] == 1
    assert engine.cache.positions_open() == []
    closes = [o for o in _orders(engine, kind=OrderType.MARKET) if o.is_reduce_only]
    assert any("why=opposite" in (o.tags or []) for o in closes)

    kept = _run(PERP, AccountType.MARGIN, path, _rule(PERP, hold_seconds=60.0))
    assert len(kept.cache.positions_open()) == 1


def test_the_default_cooldown_allows_one_entry_a_minute():
    """Bids heavy, then not, then heavy again three times inside a minute: one entry under
    the default, and one per trigger with a 1 s cooldown, the control."""
    path = [EVEN, HEAVY, EVEN, EVEN, HEAVY, EVEN, EVEN, HEAVY, EVEN, EVEN]
    config = OrderBookImbalanceConfig(
        instrument_id=PERP.id, hold_seconds=1.0, exit_on_opposite=False
    )
    slow = _run(PERP, AccountType.MARGIN, path, OrderBookImbalance(config))
    assert len(_orders(slow, kind=OrderType.LIMIT)) == 1
    fast = _run(PERP, AccountType.MARGIN, path, _rule(PERP, hold_seconds=1.0))
    assert len(_orders(fast, kind=OrderType.LIMIT)) == 3
