"""The Upbit listing short: detection, entry timing, venue choice, beta, both exits and the
book's kill switch, each through the production path beside a control that lets a healthy case
through. The world is a fake public REST: a KRW board, candles, perp bars and funding."""

from __future__ import annotations

import math
from decimal import Decimal

import numpy as np
import pytest
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.common.actor import Actor
from nautilus_trader.config import ActorConfig, LoggingConfig
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.enums import AccountType, OmsType, OrderSide, OrderType
from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Currency, Money, Price, Quantity

from till_infinity.risk import upbit_listing as book
from till_infinity.strategies.nfi import upbit_listing as rule
from till_infinity.strategies.nfi.upbit_listing import (
    STATE_KEY,
    UpbitListing,
    UpbitListingConfig,
    beta,
    choose,
    entry_reads,
    funding_received,
    invalid,
    listing_start,
    poll,
    quoted,
    symbol_for,
    t0_of,
)

H = 3_600_000
D = 24 * H
#: 2026-01-05T00:00Z, a Monday, where every engine starts.
START = 1_767_571_200_000
T0 = START + 10 * H
ENTRY = T0 + 6 * H
SLEEVE = 30_000.0
OLD = [f"KRW-OLD{k:03d}" for k in range(200)] + ["KRW-BTC"]


def btc_px(t: int) -> float:
    """BTC before START swings on a five-day sine; from START it is flat at 50,000."""
    return (
        50_000.0 * math.exp(0.02 * math.sin(2 * math.pi * (t - START) / (5 * D)))
        if t < START
        else 50_000.0
    )


class World:
    """The public REST every read goes to. `coin` and `btc` are price paths over epoch ms."""

    def __init__(self, **kw):
        self.now = lambda: START
        self.listed_at = kw.get("listed_at", T0 - 2 * H)
        self.coin = kw.get("coin", lambda t: 1.0)
        self.btc = kw.get("btc", lambda t: 50_000.0)
        self.beta_power = kw.get("beta_power", 2.0)
        self.kinds = kw.get("kinds", ("binance",))
        self.launch = kw.get("launch", {})
        self.rate = kw.get("rate", {"binance": 0.0001, "bybit": 0.0001})
        self.board_fails_from = kw.get("board_fails_from")
        self.funding_fails = kw.get("funding_fails", False)
        self.symbols = kw.get(
            "symbols", {"binance": {"NEWUSDT", "BTCUSDT"}, "bybit": {"NEWUSDT", "BTCUSDT"}}
        )
        self.market = kw.get("market", "KRW-NEW")

    def price(self, symbol: str, t: int) -> float:
        b = btc_px(t) if t < START else self.btc(t)
        if symbol == "BTCUSDT":
            return b
        return (btc_px(t) / 50_000.0) ** self.beta_power if t < START else self.coin(t)

    def krw_markets(self):
        if self.board_fails_from is not None and self.now() >= self.board_fails_from:
            raise ConnectionError("board down")
        new = [self.market] if self.now() >= self.listed_at else []
        return sorted(OLD + new)

    def days(self, m):
        if m == self.market:
            return ([T0 // D * D], True) if self.now() >= T0 else ([], True)
        return [START - k * D for k in range(200, 0, -1)], False

    def hours(self, m):
        # Upbit serves the hour in progress, so the first candle shows as trading opens.
        return list(range(T0, self.now() + 1, H)) if m == self.market else []

    def perp_symbols(self, kind):
        return set(self.symbols[kind])

    def traded_by(self, kind, symbol, at_ms):
        return self.launch.get((kind, symbol), START - 30 * D) <= at_ms

    def bars(self, kind, symbol, start_ms, end_ms):
        end = min(end_ms, self.now() // H * H - H)
        first = max(start_ms, self.launch.get((kind, symbol), START - 400 * D))
        return [
            (t, 0.0, 0.0, self.price(symbol, t + H), 0.0) for t in range(first // H * H, end + 1, H)
        ]

    def funding(self, kind, symbol, start_ms, end_ms):
        if self.funding_fails:
            raise ConnectionError("funding down")
        rate = self.rate[kind]
        first = -(-start_ms // (8 * H)) * 8 * H
        return [(t, rate) for t in range(first, min(end_ms, self.now()) + 1, 8 * H)]


def perp(symbol: str, venue: str) -> CryptoPerpetual:
    base = symbol.removesuffix("USDT")
    btc = base == "BTC"
    suffix = "-PERP" if venue == "BINANCEFUT" else "-LINEAR"
    return CryptoPerpetual(
        instrument_id=InstrumentId(Symbol(f"{symbol}{suffix}"), Venue(venue)),
        raw_symbol=Symbol(symbol),
        base_currency=Currency.from_str(base),
        quote_currency=USDT,
        settlement_currency=USDT,
        is_inverse=False,
        price_precision=1 if btc else 4,
        size_precision=3 if btc else 0,
        price_increment=Price.from_str("0.1" if btc else "0.0001"),
        size_increment=Quantity.from_str("0.001" if btc else "1"),
        max_quantity=Quantity.from_str("1000.000" if btc else "9000000"),
        min_quantity=Quantity.from_str("0.001" if btc else "1"),
        max_notional=None,
        min_notional=Money(10.0 if btc else 5.0, USDT),
        max_price=Price.from_str("900000.0" if btc else "1000.0000"),
        min_price=Price.from_str("0.1" if btc else "0.0001"),
        margin_init=Decimal("0.05"),
        margin_maint=Decimal("0.01"),
        maker_fee=Decimal("0.0002"),
        taker_fee=Decimal("0.0005"),
        ts_event=0,
        ts_init=0,
    )


class RestartConfig(ActorConfig, frozen=True):
    at_ms: int = 0
    #: When the rule comes back; 0 is at once.
    back_ms: int = 0


class Restart(Actor):
    """Stops the rule, forgets everything it held in memory, and starts it again: a deploy."""

    rule: UpbitListing | None = None

    def on_start(self) -> None:
        self.clock.set_time_alert_ns("down", self.config.at_ms * 1_000_000, self._down)
        if self.config.back_ms:
            self.clock.set_time_alert_ns("back", self.config.back_ms * 1_000_000, self._back)

    def _down(self, _event) -> None:
        Restart.rule.stop()
        if not self.config.back_ms:
            self._back(None)

    def _back(self, _event) -> None:
        target = Restart.rule
        fresh = UpbitListing(target.config, target.reader)
        names = ("counts", "seeded", "present", "last_poll_ms", "candidates", "pending", "events",
                 "realised", "switch", "kinds", "_owner", "_jobs", "_marked_hour")  # fmt: skip
        for name in names:
            setattr(target, name, getattr(fresh, name))
        target.reset()
        target.start()


def run(
    world: World, hours: int = 190, venues=("BINANCEFUT",), cache=None, restart_at=None,
    back_at: int = 0, **cfg,
):  # fmt: skip
    """The rule in an engine on five-minute quotes from the world's paths."""
    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    for venue in venues:
        engine.add_venue(
            venue=Venue(venue), oms_type=OmsType.NETTING, account_type=AccountType.MARGIN,
            base_currency=USDT, starting_balances=[Money(100_000, USDT)],
        )  # fmt: skip
        for symbol in ("NEWUSDT", "BTCUSDT"):
            inst = perp(symbol, venue)
            engine.add_instrument(inst)
            ticks = []
            for t in range(START, START + hours * H, 5 * 60_000):
                px = world.price(symbol, t)
                q = inst.make_qty(1_000_000 if symbol != "BTCUSDT" else 100)
                bid, ask = inst.make_price(px * (1 - 1e-4)), inst.make_price(px * (1 + 1e-4))
                ticks.append(QuoteTick(inst.id, bid, ask, q, q, t * 1_000_000, t * 1_000_000))
            engine.add_data(ticks)
    home = "BTCUSDT-PERP" if venues[0] == "BINANCEFUT" else "BTCUSDT-LINEAR"
    config = UpbitListingConfig(
        instrument_id=InstrumentId.from_str(f"{home}.{venues[0]}"), sleeve=SLEEVE,
        venues=tuple(venues), poll_seconds=300.0, **cfg,
    )  # fmt: skip
    strategy = UpbitListing(config, world)
    world.now = lambda: strategy.clock.timestamp_ns() // 1_000_000
    for key, raw in (cache or {}).items():
        engine.cache.add(key, raw)
    engine.add_strategy(strategy)
    if restart_at is not None:
        Restart.rule = strategy
        engine.add_actor(Restart(RestartConfig(at_ms=restart_at, back_ms=back_at)))
    engine.run()
    return engine, strategy


def orders(engine, symbol: str):
    return [o for o in engine.cache.orders() if o.instrument_id.symbol.value.startswith(symbol)]


# ---- detection ----


class TestDetection:
    def test_the_first_run_seeds_the_board_and_a_later_market_is_a_listing(self):
        """The control for every gate below: 201 markets seeded and none traded, then KRW-NEW
        appears, its first 1h candle is t0 and the short goes at t0+6h."""
        engine, s = run(World())
        assert s.counts["seeded"] == len(OLD)
        assert s.counts["noticed"] == 1, s.counts
        assert s.counts["listings"] == 1, s.counts
        assert s.counts["entries"] == 1, s.counts
        entry = next(o for o in orders(engine, "NEWUSDT") if not o.is_reduce_only)
        assert entry.side == OrderSide.SELL
        assert entry.order_type == OrderType.MARKET

    def test_a_restart_keeps_the_board_so_nothing_already_listed_looks_new(self):
        """Without the board in the cache every KRW market would be new after a deploy. The
        restart comes after the listing traded; afterwards nothing is noticed or entered."""
        engine, s = run(World(), restart_at=ENTRY + 2 * H)
        assert s.counts["noticed"] == 0, s.counts
        assert s.counts["seeded"] == 0, s.counts
        assert s.counts["entries"] == 0
        assert len([o for o in orders(engine, "NEWUSDT") if not o.is_reduce_only]) == 1

    def test_a_first_run_on_a_board_with_a_fresh_listing_trades_nothing(self):
        """The seed is the first poll, whatever is on the board: a market listed before the
        rule ever ran is seeded, not shorted."""
        _, s = run(World(listed_at=START - D))
        assert s.counts["seeded"] == len(OLD) + 1
        assert s.counts["entries"] == 0
        assert s.counts["noticed"] == 0

    def test_a_market_back_after_a_glitch_is_not_a_listing(self):
        """Absent from one poll and back, with 200 days of candles unbroken: an old market."""
        world = World()
        reads = poll(world, set(OLD) - {"KRW-OLD007"}, set())
        assert set(reads["candles"]) == {"KRW-OLD007"}
        days_, complete, _ = reads["candles"]["KRW-OLD007"]
        assert listing_start(days_, complete) is None

    def test_a_stablecoin_is_never_read_or_listed(self):
        world = World(market="KRW-USDC")
        reads = poll(world, set(OLD), set())
        assert reads["candles"] == {}
        world.now = lambda: T0 + H
        assert poll(world, set(OLD), set())["candles"] == {"KRW-USDC": None}

    def test_the_run_start_and_the_relisting_gap(self):
        """More than 30 days without a daily candle is a relisting; exactly 30 is not."""
        days_ = [0, D, 2 * D]
        assert listing_start(days_, True) == (0, False)
        assert listing_start(days_, False) is None
        gap = [0, D, D + 31 * D, D + 32 * D]
        assert listing_start(gap, False) == (D + 31 * D, True)
        assert listing_start([0, D, D + 30 * D], False) is None

    def test_t0_is_the_first_hour_candle_of_the_first_day(self):
        assert t0_of([T0 + 3 * H, T0 + 4 * H], T0 // D * D) == T0 + 3 * H
        assert t0_of([], T0 // D * D) is None
        assert t0_of([T0 + 2 * D], T0 // D * D) is None


# ---- entry ----


class TestEntry:
    def test_the_short_goes_at_the_close_of_the_hour_ending_t0_plus_6h(self):
        """Submitted 20 seconds after the entry close, never before it."""
        engine, s = run(World())
        entry = next(o for o in orders(engine, "NEWUSDT") if not o.is_reduce_only)
        at = entry.ts_init // 1_000_000
        assert ENTRY <= at <= ENTRY + 60_000, (at - ENTRY) / 1000
        event = s.counts["entries"]
        assert event == 1

    def test_a_listing_found_past_the_grace_is_late(self):
        """On the board seven hours after t0, an hour past the entry close: not traded."""
        _, s = run(World(listed_at=T0 + 7 * H))
        assert s.counts["late"] == 1, s.counts
        assert s.counts["entries"] == 0, s.counts

    def test_the_size_is_one_150th_of_the_sleeve_and_the_hedge_beta_times_it(self):
        """200 USDT short at 1.0; beta 2 from the planted history, so 400 USDT of BTC."""
        engine, _ = run(World())
        coin = next(o for o in orders(engine, "NEWUSDT") if not o.is_reduce_only)
        hedge = next(o for o in orders(engine, "BTCUSDT") if not o.is_reduce_only)
        assert float(coin.quantity) == SLEEVE / 150
        assert hedge.side == OrderSide.BUY
        assert float(hedge.quantity) == pytest.approx(2 * SLEEVE / 150 / 50_000, abs=0.001)
        assert "leverage=1" in coin.tags
        assert "margin=isolated" in coin.tags


class TestVenue:
    def reads(self, world, venues=(("BINANCEFUT", "binance"), ("BYBIT", "bybit"))):
        world.now = lambda: ENTRY + 20_000
        return entry_reads(world, "NEW", T0, ENTRY, venues)

    def test_the_less_negative_quote_wins(self):
        got = self.reads(World(rate={"binance": -0.001, "bybit": -0.0002}))
        assert got["pick"][0] == "BYBIT"
        got = self.reads(World(rate={"binance": -0.0002, "bybit": -0.001}))
        assert got["pick"][0] == "BINANCEFUT"

    def test_binance_on_a_tie(self):
        assert (
            self.reads(World(rate={"binance": 0.0001, "bybit": 0.0001}))["pick"][0] == "BINANCEFUT"
        )

    def test_a_perp_younger_than_a_day_at_t0_does_not_qualify(self):
        """Bybit's better quote loses when its perp launched 23 hours before t0; at 25 it wins."""
        rates = {"binance": -0.001, "bybit": 0.0}
        young = World(rate=rates, launch={("bybit", "NEWUSDT"): T0 - 23 * H})
        assert self.reads(young)["pick"][0] == "BINANCEFUT"
        old = World(rate=rates, launch={("bybit", "NEWUSDT"): T0 - 25 * H})
        assert self.reads(old)["pick"][0] == "BYBIT"

    def test_neither_venue_is_no_perp(self):
        """No perp anywhere rests `no_perp`; the engine control is the first detection test."""
        world = World(symbols={"binance": {"BTCUSDT"}, "bybit": {"BTCUSDT"}})
        assert self.reads(world)["pick"] is None
        _, s = run(world)
        assert s.counts["no_perp"] == 1
        assert s.counts["entries"] == 0

    def test_the_order_goes_to_the_chosen_venue(self):
        engine, s = run(
            World(rate={"binance": -0.001, "bybit": 0.0}), venues=("BINANCEFUT", "BYBIT")
        )
        assert s.counts["entries"] == 1
        entry = next(o for o in orders(engine, "NEWUSDT") if not o.is_reduce_only)
        assert entry.instrument_id.venue.value == "BYBIT"

    def test_the_quote_is_the_last_settlement_scaled_by_its_own_interval(self):
        """A 4-hour interval doubles the 8-hour scale; one older than 9 hours is no quote."""
        rows = [(ENTRY - 8 * H, 0.0001), (ENTRY - 4 * H, -0.0002)]
        assert quoted(rows, ENTRY) == pytest.approx(-0.0002 * 6)
        assert quoted([(ENTRY - 8 * H, 0.0001)], ENTRY) == pytest.approx(0.0003)
        assert math.isnan(quoted([(ENTRY - 10 * H, 0.0001)], ENTRY))
        assert choose([("A", "bybit", math.nan), ("B", "binance", math.nan)])[0] == "A"

    def test_the_symbol_prefixes_in_the_measured_order(self):
        assert symbol_for("PEPE", {"1000PEPEUSDT", "1000000PEPEUSDT"}) == "1000PEPEUSDT"
        assert symbol_for("NEW", {"NEWUSDT", "1000NEWUSDT"}) == "NEWUSDT"
        assert symbol_for("NEW", {"NEWUSDC"}) is None


class TestBeta:
    def history(self, power: float, hours: int = 1600, noise: float = 0.0, seed: int = 3):
        rng = np.random.default_rng(seed)
        btc, coin = {}, {}
        for k in range(hours):
            t = ENTRY - H - (hours - k) * H
            btc[t] = btc_px(t)
            coin[t] = (btc[t] / 50_000) ** power * math.exp(noise * rng.normal())
        return coin, btc

    def test_a_planted_beta_is_read_back_and_clipped(self):
        assert beta(*self.history(2.0), ENTRY - H) == pytest.approx(2.0, abs=1e-9)
        assert beta(*self.history(1.4, noise=0.002), ENTRY - H) == pytest.approx(1.4, abs=0.1)
        assert beta(*self.history(5.0), ENTRY - H) == 3.0
        assert beta(*self.history(-1.0), ENTRY - H) == 0.0

    def test_under_twenty_returns_is_one(self):
        """21 days of history is 20 returns and is read; 20 days is 19 and is not."""
        enough = self.history(2.0, hours=72 + 21 * 24 + 1)
        assert beta(*enough, ENTRY - H) == pytest.approx(2.0, abs=1e-9)
        short = self.history(2.0, hours=72 + 20 * 24)
        assert beta(*short, ENTRY - H) == 1.0

    def test_the_last_72_hours_are_not_read(self):
        """A crash in the 72 hours before the entry bar leaves the beta where it was."""
        coin, btc = self.history(2.0)
        for t in range(ENTRY - H - 72 * H, ENTRY - H, H):
            coin[t] = coin[t] * (0.2 if (t // H) % 2 else 5.0)
        assert beta(coin, btc, ENTRY - H) == pytest.approx(2.0, abs=1e-9)


# ---- exits ----


class TestExits:
    def test_the_pair_closes_at_168_hours(self):
        """Flat prices: no stop, no bound; both legs close at market at the hold's end."""
        engine, s = run(World())
        assert s.counts["held_out"] == 1, s.counts
        assert s.counts["closed"] == 1, s.counts
        exits = [
            o
            for o in engine.cache.orders()
            if o.is_reduce_only and o.order_type == OrderType.MARKET
        ]
        assert {o.instrument_id.symbol.value for o in exits} == {"NEWUSDT-PERP", "BTCUSDT-PERP"}
        assert all(ENTRY + 168 * H <= o.ts_init // 1_000_000 < ENTRY + 169 * H for o in exits)
        assert not engine.cache.positions_open()

    def test_the_venue_stop_at_plus_50_percent_closes_the_hedge_too(self):
        """At 1.6 the stop held at 1.5x the fill fires; the hedge follows at market. The
        control is the hold test: at 1.45 nothing stops."""
        engine, s = run(World(coin=lambda t: 1.6 if t >= ENTRY + 40 * H else 1.0))
        stop = next(o for o in orders(engine, "NEWUSDT") if o.order_type == OrderType.STOP_MARKET)
        assert float(stop.trigger_price) == pytest.approx(0.9999 * 1.5, abs=1e-4)
        assert s.counts["stopped"] == 1, s.counts
        assert s.counts["held_out"] == 0, s.counts
        hedge_exit = next(o for o in orders(engine, "BTCUSDT") if o.is_reduce_only)
        assert stop.is_closed
        assert hedge_exit.ts_init == stop.ts_last, "the hedge waited for a tick"
        assert any(tag.startswith("close=stop at") for tag in hedge_exit.tags), hedge_exit.tags
        assert not engine.cache.positions_open()
        _, calm = run(World(coin=lambda t: 1.45 if t >= ENTRY + 40 * H else 1.0))
        assert calm.counts["stopped"] == 0
        assert calm.counts["held_out"] == 1

    def test_the_event_bound_flattens_on_price_and_hedge_together(self):
        """Coin +40% under its stop and BTC halved: -40% on the short and -100% on the beta-2
        hedge, together -140% of notional. The control is the same rise with BTC flat."""
        up = lambda t: 1.4 if t >= ENTRY + 30 * H else 1.0  # noqa: E731
        crash = lambda t: 25_000.0 if t >= ENTRY + 30 * H else 50_000.0  # noqa: E731
        engine, s = run(World(coin=up, btc=crash))
        assert s.counts["bound"] == 1, s.counts
        assert s.counts["stopped"] == 0, s.counts
        assert not engine.cache.positions_open()
        _, held = run(World(coin=up))
        assert held.counts["bound"] == 0
        assert held.counts["held_out"] == 1

    def test_funding_counts_each_settlement_after_the_fill_at_its_hours_close(self):
        rows = [(ENTRY, 0.001), (ENTRY + 8 * H, 0.001), (ENTRY + 16 * H, -0.002)]
        closes = {ENTRY + 8 * H: 2.0, ENTRY + 16 * H: 1.0}
        got = funding_received(rows, closes, qty=100, entry_px=1.0, after_ms=ENTRY + 20_000)
        assert got == pytest.approx(0.001 * 100 * 2.0 - 0.002 * 100 * 1.0)


# ---- the book's kill switch ----


class TestKillSwitch:
    def halted_cache(self, loss: float) -> dict:
        switch = book.Switch(since_ms=START - 10 * D, closes=[(START - D, loss)])
        return {book.HALT_KEY: switch.state()}

    def test_a_90_day_loss_of_3_percent_stops_entries(self):
        """-901 on a 30,000 sleeve is -3.003%: the next listing rests `book_halt`. -899 trades."""
        _, s = run(World(), cache=self.halted_cache(-901.0))
        assert s.counts["book_halt"] >= 1, s.counts
        assert s.counts["entries"] == 0, s.counts
        _, ok = run(World(), cache=self.halted_cache(-899.0))
        assert ok.counts["entries"] == 1

    def test_the_halt_survives_a_restart_and_lifts_only_by_hand(self):
        """Restored from its cached state it is still halted; with the key gone it is not, and
        its window starts at the reset, so the loss before it no longer counts."""
        switch = book.Switch(since_ms=START)
        switch.closed(-1_000.0, START + H)
        assert switch.check(0.0, 30_000.0, START + H)
        kept = book.Switch.restore(switch.state(), START + 2 * H)
        assert kept.blocks(0)[0] == "book_halt"
        fresh = book.Switch.restore(None, START + 3 * H)
        assert fresh.blocks(0) == ("", "")
        assert fresh.check(0.0, 30_000.0, START + 3 * H) == ""

    def test_losses_older_than_90_days_do_not_count(self):
        switch = book.Switch(since_ms=START - 200 * D, closes=[(START - 91 * D, -5_000.0)])
        assert switch.check(0.0, 30_000.0, START) == ""
        switch.closed(-901.0, START)
        assert switch.check(0.0, 30_000.0, START) != ""

    def test_floating_loss_counts_toward_the_halt(self):
        assert book.Switch(since_ms=START).check(-901.0, 30_000.0, START) != ""
        assert book.Switch(since_ms=START).check(-899.0, 30_000.0, START) == ""

    def test_at_most_six_open_events(self):
        assert book.Switch().blocks(5) == ("", "")
        assert book.Switch().blocks(6)[0] == "max_open"

    def test_a_board_down_for_three_hours_at_the_entry_close_is_stale(self):
        """Polls fail from t0+3h, so the board is 3h old at the entry close: `stale_upbit`."""
        _, s = run(World(board_fails_from=T0 + 3 * H))
        assert s.counts["stale_upbit"] == 1, s.counts
        assert s.counts["entries"] == 0, s.counts
        _, ok = run(World(board_fails_from=ENTRY + H))
        assert ok.counts["entries"] == 1

    def test_a_funding_history_that_never_reads_is_stale(self):
        _, s = run(World(funding_fails=True))
        assert s.counts["stale_funding"] == 1, s.counts
        assert s.counts["entries"] == 0, s.counts

    def test_stale_ages(self):
        assert book.stale({"upbit": 2 * H, "bars": 0.0, "funding": 0.0}) == ("", "")
        assert book.stale({"upbit": 2 * H + 1})[0] == "stale_upbit"
        assert book.stale({"bars": None})[0] == "stale_bars"

    def test_the_event_bound_is_minus_100_percent(self):
        assert book.bound_hit(-200.0, 200.0)
        assert not book.bound_hit(-199.0, 200.0)


# ---- restart and configuration ----


class TestRestart:
    def test_an_open_pair_is_rebuilt_and_still_closes_at_168_hours(self):
        """Restarted a day into the hold with memory wiped: the event comes back from the cache,
        the venue's stop is still the one guarding it, and the hold's end closes both legs."""
        engine, s = run(World(), restart_at=ENTRY + 24 * H)
        assert s.counts["held_out"] == 1, s.counts
        assert s.counts["closed"] == 1, s.counts
        stops = [o for o in orders(engine, "NEWUSDT") if o.order_type == OrderType.STOP_MARKET]
        assert len(stops) == 1
        assert not engine.cache.positions_open()

    def test_a_short_stopped_while_the_node_was_down_closes_its_hedge_on_return(self):
        """Down from a day into the hold to two days in; the stop fires on the venue meanwhile.
        On return the record still holds the pair, the venue does not hold the short, and the
        hedge is closed and the event booked; the control is the rebuild test above."""
        world = World(coin=lambda t: 1.6 if t >= ENTRY + 30 * H else 1.0)
        engine, s = run(world, restart_at=ENTRY + 24 * H, back_at=ENTRY + 48 * H)
        assert s.counts["closed"] == 1, s.counts
        assert s.counts["held_out"] == 0, s.counts
        assert not engine.cache.positions_open()
        hedge_exit = next(o for o in orders(engine, "BTCUSDT") if o.is_reduce_only)
        assert hedge_exit.ts_init // 1_000_000 >= ENTRY + 48 * H

    def test_the_record_round_trips(self):
        engine, s = run(World(), hours=30)
        raw = engine.cache.get(STATE_KEY)
        other = UpbitListing(s.config, s.reader)
        other.restore(raw)
        assert other.record() == raw
        assert set(other.events) == {f"NEW-{T0}"}
        assert other._owner
        assert {role for _, role in other._owner.values()} >= {"coin_entry", "stop"}


class TestConfig:
    def test_a_zero_sleeve_or_a_desk_off_its_venue_refuses_to_start(self):
        iid = InstrumentId.from_str("BTCUSDT-PERP.BINANCEFUT")
        assert invalid(UpbitListingConfig(instrument_id=iid, sleeve=SLEEVE)) == ""
        assert "sleeve" in invalid(UpbitListingConfig(instrument_id=iid))
        bybit = InstrumentId.from_str("BTCUSDT-LINEAR.BYBIT")
        assert "BINANCEFUT" in invalid(UpbitListingConfig(instrument_id=bybit, sleeve=SLEEVE))

    def test_off_by_default_and_nameable_alone(self, monkeypatch):
        from till_infinity.facts.books import DEFAULT_RULES
        from till_infinity.node import desks

        assert "upbit_listing" not in DEFAULT_RULES
        monkeypatch.setenv("TRADING_STRATEGIES", "upbit_listing")
        assert desks.rules() == ("upbit_listing",)
        assert desks.listing_venues() == ("BINANCEFUT", "BYBIT")
        monkeypatch.delenv("TRADING_STRATEGIES")
        assert desks.listing_venues() == ()

    def test_the_settings(self, monkeypatch):
        from till_infinity.strategies.nfi import _upbit

        assert _upbit.settings() == _upbit.Settings(0.0, ("BINANCEFUT", "BYBIT"))
        monkeypatch.setenv("TRADING_UPBIT_SLEEVE", "15000")
        monkeypatch.setenv("TRADING_UPBIT_VENUES", "bybit")
        assert _upbit.settings() == _upbit.Settings(15_000.0, ("BYBIT",))
        monkeypatch.setenv("TRADING_UPBIT_SLEEVE", "-1")
        with pytest.raises(ValueError, match="negative"):
            _upbit.settings()


def test_the_constants_are_the_pre_registrations():
    """Changing one is a new pre-registration, not an edit: this is where a diff shows it."""
    assert (rule.ENTRY_LAG_MS, rule.HOLD_MS, rule.STOP, rule.SIZE_SHARE) == (
        6 * H,
        168 * H,
        0.5,
        1 / 150,
    )
    assert (rule.RELIST_GAP_MS, rule.PERP_AGE_MS) == (30 * D, D)
    assert (rule.BETA_HOURS, rule.BETA_GAP_HOURS, rule.BETA_MIN) == (1440, 72, 20)
    assert (book.EVENT_BOUND, book.LOSS_LIMIT, book.LOSS_WINDOW_MS) == (-1.0, -0.03, 90 * D)
    assert (book.MAX_OPEN, book.STALE_MS) == (6, 2 * H)
