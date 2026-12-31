"""room's longs on spot or a perp: `_venue.choose` picks the cheapest perp that passes every
check and spot when none does, the leverage keeps liquidation past the stop and the coin's
worst hour, and with `TRADING_ROOM_LONG_VENUE` unset every long is bought on spot as before."""

from __future__ import annotations

from dataclasses import replace

import pytest
from _room_kit import GaugeReplay, GaugeReplayConfig, bars, calm, coin
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.enums import AccountType, OmsType, OrderSide, OrderType, TriggerType
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.objects import Money
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from test_room_short_orders import CONTRACT, ZKP, path, perp, ramp

from till_infinity.risk.room import actors
from till_infinity.strategies.room import _signal
from till_infinity.strategies.room import room as room_module
from till_infinity.strategies.room._calls import Call, Rules, Trade
from till_infinity.strategies.room._perps import ShortRules, ShortTrade
from till_infinity.strategies.room._settings import long_venue
from till_infinity.strategies.room._venue import (
    SPOT,
    Quote,
    VenueRules,
    choose,
    long_stop_distance,
    perp_leverage,
    worst_drop,
)
from till_infinity.strategies.room.room import Room, RoomConfig, zone

RULES = VenueRules()
PERP_ROWS = ("Perp USDT", "Long", "3x isolated")
D = long_stop_distance(1 / 1.036, 1.0, ((0.0, 0.6), (0.5, 0.4)), 0.07)
NOTIONAL = 50.0


def quote(symbol: str = "ZKPUSDT", **over) -> Quote:
    """A perp that passes every check: $2M a day, a 0.1% book, 0.01% funding, tier 25x."""
    fields = {"settle": symbol[-4:], "taker": 0.00055, "volume_24h": 2e6, "spread": 0.001,
              "funding_8h": 0.0001, "tier_max": 25.0} | over  # fmt: skip
    return Quote(symbol, **fields)


# ---- the choice ----


def test_the_cheaper_perp_is_chosen_and_swapping_their_funding_swaps_the_choice():
    """Two perps that pass: the one paying less funding over the hold wins; with the rates
    swapped - the control - the other does. Either beats spot, which is only a fallback."""
    usdt, usdc = quote("ZKPUSDT", funding_8h=0.0003), quote("ZKPPERP", funding_8h=0.0)
    picked = choose(D, 0.02, NOTIONAL, [usdt, usdc], RULES)
    assert (picked.symbol, picked.reason) == ("ZKPPERP", "cheapest")
    usdt, usdc = quote("ZKPUSDT", funding_8h=0.0), quote("ZKPPERP", funding_8h=0.0003)
    assert choose(D, 0.02, NOTIONAL, [usdt, usdc], RULES).symbol == "ZKPUSDT"


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"funding_8h": 0.0006}, "funding"),
        ({"volume_24h": 199 * NOTIONAL}, "volume"),
        ({"spread": 0.006}, "spread"),
        ({"spread": float("nan")}, "spread"),
        ({"tier_max": 0.0}, "tier"),
    ],
    ids=["funding", "volume", "spread", "no-book", "tier"],
)
def test_a_perp_failing_one_check_leaves_the_long_on_spot_with_that_reason(over, why):
    """Each check alone sends the long to spot and is named; the same perp without the
    failing field - the control - is chosen."""
    failed = choose(D, 0.02, NOTIONAL, [quote(**over)], RULES)
    assert (failed.symbol, failed.leverage, failed.reason) == (SPOT, 1, why)
    assert failed.rejected == (("ZKPUSDT", why),)
    assert choose(D, 0.02, NOTIONAL, [quote()], RULES).perp


def test_a_coin_with_no_perp_is_bought_on_spot():
    assert choose(D, 0.02, NOTIONAL, [], RULES).reason == "no_perp"


def test_one_failing_perp_does_not_stop_its_sibling_from_being_chosen():
    """The USDC perp's book is too wide; the USDT perp still trades, and the USDC is listed
    as passed over so a perp never chosen is visible."""
    picked = choose(D, 0.02, NOTIONAL, [quote("ZKPPERP", spread=0.01), quote()], RULES)
    assert picked.symbol == "ZKPUSDT"
    assert picked.rejected == (("ZKPPERP", "spread"),)


# ---- the leverage ----


def test_a_gappy_coin_gets_less_leverage_than_a_quiet_one_within_the_caps():
    """At room's 9.6% stop: a coin whose worst hour was 2% gets 3x, 30% gets 2x, 50% gets 1x.
    The control: a 2% stop on a quiet coin reaches the config cap of 5, and a tier of 2x
    caps it at 2."""
    assert pytest.approx(0.096, abs=0.001) == D
    assert perp_leverage(D, 0.02, quote(), RULES) == 3
    assert perp_leverage(D, 0.30, quote(), RULES) == 2
    assert perp_leverage(D, 0.50, quote(), RULES) == 1
    assert perp_leverage(0.02, 0.01, quote(), RULES) == 5
    assert perp_leverage(0.02, 0.01, quote(tier_max=2.0), RULES) == 2


def test_funding_paid_over_the_hold_takes_leverage_off():
    """A 9% stop needs 22.5% plus 2.5% maintenance: 4x exactly. 0.02% per 8h over 14 days
    adds 0.84% of margin and takes it to 3x; no funding - the control - keeps 4x."""
    assert perp_leverage(0.09, 0.0, quote(funding_8h=0.0), RULES) == 4
    assert perp_leverage(0.09, 0.0, quote(funding_8h=0.0002), RULES) == 3


def test_the_worst_hour_is_the_deepest_low_under_the_prior_close():
    close = [1.0, 1.0, 1.0, 1.0]
    low = [1.0, 0.95, 0.80, 0.99]
    assert worst_drop(low, close, 720) == pytest.approx(0.20)
    assert worst_drop(low, close, 1) == pytest.approx(0.01)


# ---- the switch ----


@pytest.mark.parametrize(("said", "venue"), [(None, "spot"), ("spot", "spot"), ("AUTO", "auto")])
def test_the_chooser_is_off_unless_the_operator_says_auto(said, venue, monkeypatch):
    monkeypatch.delenv("TRADING_ROOM_LONG_VENUE", raising=False)
    if said is not None:
        monkeypatch.setenv("TRADING_ROOM_LONG_VENUE", said)
    assert long_venue() == venue


def test_an_unknown_venue_is_refused_at_start(monkeypatch):
    monkeypatch.setenv("TRADING_ROOM_LONG_VENUE", "perp")
    with pytest.raises(ValueError, match="TRADING_ROOM_LONG_VENUE"):
        long_venue()


# ---- in an engine ----

SPOT_ZKP = coin("ZKPUSDT", "BYBIT")


class LongProbe(Room):
    """`room` with one A call placed through `_place` on spot ZKP's bar `at`."""

    def __init__(
        self, config: RoomConfig, at: int, margin: str, fresh: bool = True, halted: bool = False
    ):
        super().__init__(config)
        self.at, self.seen, self.margin = at, 0, margin
        #: Whether the perps list is current when the call comes; and the long halt set.
        self.fresh, self.halted = fresh, halted
        self.sent: list[dict] = []

    def _margin_held(self) -> str:
        return self.margin

    def on_start(self) -> None:
        super().on_start()
        self.listed = {"ZKP": [replace(CONTRACT, spread=0.001)]}
        self.subscribe_bars(self._hourly(SPOT_ZKP.id))
        self.subscribe_bars(self._hourly(ZKP.id))

    def on_bar(self, bar) -> None:
        super().on_bar(bar)
        if bar.bar_type.instrument_id != SPOT_ZKP.id:
            return
        self.seen += 1
        if self.seen == self.at:
            px = float(bar.close)
            if self.fresh:
                self.gauges[actors.PERPS] = {"at": self.clock.timestamp_ns() // 1_000_000}
            if self.halted:
                self.calls.halt.halted = "set by the test"
            self._place(Call(SPOT_ZKP.id, *zone(px), 0.15, "scanner A", 1.0), px, "A")


def run_long(
    prices: list[float],
    margin: str = "ISOLATED_MARGIN",
    monkeypatch=None,
    balance: float = 10_000.0,
    **probe,
):
    e = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    e.add_venue(
        venue=Venue("BYBIT"),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=None,
        starting_balances=[Money(balance, USDT)],
    )
    anchor = coin("BTCUSDT", "BYBIT")
    for i in (anchor, perp("BTCUSDT"), ZKP, SPOT_ZKP):
        e.add_instrument(i)
    for instrument in (ZKP, SPOT_ZKP):
        b, q = bars(instrument, path(prices))
        e.add_data(b)
        e.add_data(q)
    e.add_actor(GaugeReplay(GaugeReplayConfig(every_hour=calm([]), hours=len(prices))))
    config = RoomConfig(
        instrument_id=anchor.id, host_gauges=False, manage_step="1-HOUR", track=("ZKPUSDT",)
    )
    p = LongProbe(config, at=2, margin=margin, **probe)
    monkeypatch.setattr(room_module.sig, "publish", lambda _s, payload: p.sent.append(payload))
    e.add_strategy(p)
    e.run()
    return e, p


def _buys(e, instrument):
    return [
        o
        for o in e.cache.orders(instrument_id=instrument.id)
        if o.side == OrderSide.BUY and o.order_type == OrderType.LIMIT
    ]


def test_unset_every_long_is_bought_on_spot_and_auto_moves_it_to_the_perp(monkeypatch):
    """With the setting unset the call buys spot and no perp; under `auto` on an isolated
    account the same call buys the perp at its chosen leverage, stopped on the mark price,
    and buys no spot. An account not on isolated margin - the control - stays on spot."""
    monkeypatch.delenv("TRADING_ROOM_LONG_VENUE", raising=False)
    e, _ = run_long([1.0] * 6, monkeypatch=monkeypatch)
    assert _buys(e, SPOT_ZKP)
    assert not _buys(e, ZKP)

    monkeypatch.setenv("TRADING_ROOM_LONG_VENUE", "auto")
    e, p = run_long([1.0] * 6, monkeypatch=monkeypatch)
    legs = _buys(e, ZKP)
    assert legs
    assert not _buys(e, SPOT_ZKP)
    assert all("leverage=3" in o.tags and "margin=isolated" in o.tags for o in legs)
    (stop,) = [
        o for o in e.cache.orders(instrument_id=ZKP.id) if o.order_type == OrderType.STOP_MARKET
    ]
    assert stop.trigger_type == TriggerType.MARK_PRICE
    assert p.perp_longs.holds("ZKP")

    e, _ = run_long([1.0] * 6, margin="REGULAR_MARGIN", monkeypatch=monkeypatch)
    assert _buys(e, SPOT_ZKP)
    assert not _buys(e, ZKP)


def test_a_perp_long_alerts_as_a_perp_and_a_spot_long_as_spot(monkeypatch):
    """The entry and the close of the same call name the market traded: `Perp USDT`, `Long`
    and `3x isolated` under `auto`, `Spot` with no leverage when unset - the control."""
    monkeypatch.setenv("TRADING_ROOM_LONG_VENUE", "auto")
    prices = [1.0] * 3 + ramp(1.0, 0.85, 6)
    _, p = run_long(prices, monkeypatch=monkeypatch)
    heads = [s["signal"]["head"] for s in p.sent]
    assert any("BUY" in h and "(Bybit Perp USDT)" in h for h in heads)
    assert any("CLOSED" in h and "(Bybit Perp USDT)" in h for h in heads)
    for sent in p.sent:
        rows = dict(sent["signal"]["rows"])
        assert (rows["Market"], rows["Side"], rows["Leverage"]) == (
            "Perp USDT",
            "Long",
            "3x isolated",
        )

    monkeypatch.delenv("TRADING_ROOM_LONG_VENUE")
    _, p = run_long(prices, monkeypatch=monkeypatch)
    heads = [s["signal"]["head"] for s in p.sent]
    assert heads
    assert all("(Bybit Spot)" in h for h in heads)
    assert all("Leverage" not in dict(s["signal"]["rows"]) for s in p.sent)


# ---- every alert kind ----


ETH_PERP = TestInstrumentProvider.ethusdt_perp_binance()
ETH_SPOT = TestInstrumentProvider.ethusdt_binance()
REASONS = ("TARGET +15%", "STOP", "TRAILING STOP", "BREAK-EVEN STOP", "closed by book: sigma")


def _perp_long(why: str) -> ShortTrade:
    return ShortTrade(
        id=1, instrument=str(ETH_PERP.id), source="scanner A", lo=96.5, hi=100.0, stop=89.8,
        first_stop=89.8, target_pct=0.15, added_ms=0, entry=99.0, spent=99.0, risk=10.0,
        pnl=5.0, reason=why, leverage=3, settle="USDT", base="ETH",
    )  # fmt: skip


def _spot_long(why: str) -> Trade:
    return Trade(
        id=1, instrument=str(ETH_SPOT.id), source="scanner A", lo=96.5, hi=100.0, stop=89.8,
        first_stop=89.8, target_pct=0.15, added_ms=0, entry=99.0, cost=99.0, risk=10.0,
        pnl=5.0, reason=why,
    )  # fmt: skip


@pytest.mark.parametrize("why", REASONS)
def test_every_alert_kind_names_the_market_the_long_was_traded_on(why):
    """Entry and every close - target, stop, trail, break-even, the book's - of a perp long
    read `Perp USDT`, `Long`, `3x isolated` and never `Spot`; the same rule's spot long -
    the control - reads `Spot` and carries no leverage."""
    legs = [(100.0, 0.6), (98.3, 0.4)]
    trade = _perp_long(why)
    for payload in (
        _signal.entry(ETH_PERP, trade, legs, ShortRules(), margin="isolated"),
        _signal.closed(ETH_PERP, trade, "isolated"),
    ):
        rows = dict(payload["signal"]["rows"])
        assert (rows["Market"], rows["Side"], rows["Leverage"]) == (
            "Perp USDT",
            "Long",
            "3x isolated",
        )
        assert "(Binance Perp USDT)" in payload["signal"]["head"]
        assert "Spot" not in payload["signal"]["head"]
    trade = _spot_long(why)
    for payload in (_signal.entry(ETH_SPOT, trade, legs, Rules()), _signal.closed(ETH_SPOT, trade)):
        assert "(Binance Spot)" in payload["signal"]["head"]
        assert "Leverage" not in dict(payload["signal"]["rows"])


# ---- the guards a perp long shares with spot ----


def test_a_stale_perps_list_keeps_the_long_on_spot(monkeypatch):
    """No perps read inside `short_stale_hours`: the call buys spot, counted as `stale`;
    the first engine test, with the list fresh, is the control that buys the perp."""
    monkeypatch.setenv("TRADING_ROOM_LONG_VENUE", "auto")
    e, _ = run_long([1.0] * 6, monkeypatch=monkeypatch, fresh=False)
    assert _buys(e, SPOT_ZKP)
    assert not _buys(e, ZKP)


def test_a_perp_whose_wallet_cannot_post_the_margin_leaves_the_long_on_spot(monkeypatch):
    """The perp is cheapest, but its wallet holds under the margin: the choice falls to spot,
    counted as `venue_unfunded`, rather than to a perp that refuses every size - which on an
    empty Binance futures wallet dropped every Binance call. Funded, the first engine test
    is the control that buys the perp."""
    monkeypatch.setenv("TRADING_ROOM_LONG_VENUE", "auto")
    said: list[dict] = []
    monkeypatch.setattr(room_module, "refusal", lambda _s, **kw: said.append(kw))
    e, _ = run_long([1.0] * 6, monkeypatch=monkeypatch, balance=1.0)
    assert not _buys(e, ZKP)
    (venue,) = [k for k in said if str(k.get("why", "")).startswith("venue_")]
    assert venue["why"] == "venue_unfunded"
    assert venue["chosen"] == SPOT
    assert "unfunded" in venue["rejected"]
    assert not any("on the perp" in str(k.get("why", "")) for k in said)


def test_a_halted_long_book_buys_no_perp_either(monkeypatch):
    """With the spot calls' drawdown halt set the call buys nothing anywhere; unhalted - the
    control in the first engine test - it buys the perp."""
    monkeypatch.setenv("TRADING_ROOM_LONG_VENUE", "auto")
    e, _ = run_long([1.0] * 6, monkeypatch=monkeypatch, halted=True)
    assert not _buys(e, ZKP)
    assert not _buys(e, SPOT_ZKP)


def _held_perp_long(room: Room, pnl: float = 0.0) -> ShortTrade:
    trade = _perp_long("")
    trade.instrument, trade.status, trade.source = str(ZKP.id), "open", "scanner A"
    room.perp_longs.trades[trade.instrument] = trade
    room.perp_longs.switch.realised = pnl
    return trade


def _plain_room(**cfg) -> Room:
    return Room(RoomConfig(instrument_id=coin("BTCUSDT", "BYBIT").id, **cfg))


def test_a_perp_long_counts_against_the_long_caps():
    """At `max_open=1` a live perp long leaves no room for a spot call, and fills the
    scanner count; with none held - the control - the cap is open."""
    room = _plain_room(max_open=1)
    assert room._long_capped() == ""
    _held_perp_long(room)
    assert room.calls.live() == 1
    assert room.calls.live("scanner") == 1
    assert room._long_capped() == "1 calls already live"


def test_perp_long_losses_draw_down_the_one_long_budget():
    """-130 realised on perp longs takes 500 of long capital 26% under its peak and halts
    the spot calls' book too; -100 - the control - is 20% and does not."""
    room = _plain_room(capital=500.0)
    room.perp_longs.trades.clear()
    room.perp_longs.switch.realised = -100.0
    assert not room.calls.halt.check(room.calls.equity())
    room.perp_longs.switch.realised = -130.0
    assert room.calls.halt.check(room.calls.equity())


def test_a_closed_trade_s_bars_stay_while_another_book_holds_the_instrument():
    """A short closed on ZKP's perp while a perp long holds it keeps the bars that manage
    the long; with nothing held there - the control - they are dropped."""
    for held, dropped in ((True, []), (False, [str(ZKP.id)])):
        room = _plain_room()
        gone: list[str] = []
        room.unsubscribe_bars = lambda bar_type, gone=gone: gone.append(str(bar_type.instrument_id))
        closed = _perp_long("STOP")
        closed.instrument = str(ZKP.id)
        room.shorts.closed.append(closed)
        if held:
            _held_perp_long(room)
        room._unwatch_closed()
        assert gone == dropped


def test_the_long_halt_stops_perp_long_entries_and_the_short_side_does_not_answer_to_it():
    """With the spot calls halted a perp long is refused at `place`, and a leg filling then
    is covered; the shorts, on their own switch, are not halted by it - the control."""
    room = _plain_room()
    assert room.perp_longs.halted_elsewhere() == ""
    room.calls.halt.halted = "set by the test"
    assert room.perp_longs.halted_elsewhere() == "set by the test"
    call = Call(ZKP.id, 0.965, 1.0, 0.15, "scanner A", 1.0)
    assert room.perp_longs.place(call, 1.0, CONTRACT, 3).startswith("halted")
    assert room.shorts.halted_elsewhere() == ""
