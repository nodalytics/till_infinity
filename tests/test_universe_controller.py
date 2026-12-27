"""Desks for scanned coins: added while the node runs, retired only once flat.

The trader is a stand-in that registers each strategy on a real bus, cache and
portfolio and records starts and removals; the cache, the roster and the sweeper are
the production ones, since a desk removed with a live position is what the sweeper
would close.
"""

from __future__ import annotations

import json
import os

import pytest
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import MessageBus, TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.model.enums import OmsType, OrderSide
from nautilus_trader.model.identifiers import PositionId, StrategyId, TradeId, TraderId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.position import Position
from nautilus_trader.portfolio.portfolio import Portfolio
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs

from till_infinity.node import desks
from till_infinity.node.universe import UniverseController, UniverseControllerConfig
from till_infinity.risk.universe import roster
from till_infinity.strategies._exit import out_of_universe
from till_infinity.strategies._sweep import Sweeper, SweeperConfig
from till_infinity.utils import topics

TRADER = TraderId("TESTER-001")
VENUE = "BINANCE"
ETH = TestInstrumentProvider.ethusdt_binance()
BTC = TestInstrumentProvider.btcusdt_binance()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in [k for k in os.environ if k.startswith(("TRADING_", "TILL_"))]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TRADING_VENUES", VENUE)
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin nfi_v2 nfi_v3 nfi_v6")
    monkeypatch.setenv(f"TRADING_SCAN_{VENUE}", "1")
    monkeypatch.setenv("TRADING_DESKS_PER_CORE", "1000")
    # A bar rule beside the NFI legs, so a seat opens desks of two kinds.
    monkeypatch.setattr(desks, "SCANNED", ("hurst_vpin", "nfi_v2", "nfi_v3", "nfi_v6"))


class Trader:
    """Registers what it is given and records what it is asked to do with it."""

    def __init__(self, node: Node) -> None:
        self.node = node
        self.held: dict = {}
        self.started: list = []
        self.removed: list = []

    def strategy_ids(self):
        return list(self.held)

    def actors(self):
        return [self.node.screener]

    def strategies(self):
        return list(self.held.values())

    def add_strategy(self, strategy) -> None:
        strategy.register(
            trader_id=TRADER,
            portfolio=self.node.portfolio,
            msgbus=self.node.msgbus,
            cache=self.node.cache,
            clock=TestClock(),
        )
        self.held[strategy.id] = strategy

    def start_strategy(self, strategy_id) -> None:
        self.started.append(strategy_id)

    def remove_strategy(self, strategy_id) -> None:
        self.held.pop(strategy_id)
        self.removed.append(strategy_id)


class Screener:
    """The screener as the controller reads it: an id, and a warm frame to hand over or None."""

    def __init__(self) -> None:
        self.id = f"NfiScreener-{VENUE}"
        self.warm = True
        self.spawned = 0

    def note_spawned(self) -> None:
        self.spawned += 1

    def seed(self, symbol: str):
        from till_infinity.strategies.nfi._nfi import Frame

        return Frame() if self.warm else None


class Node:
    def __init__(self, instruments=(ETH, BTC)) -> None:
        self.clock = TestClock()
        self.msgbus = MessageBus(trader_id=TRADER, clock=self.clock)
        self.cache = Cache(database=None)
        self.portfolio = Portfolio(msgbus=self.msgbus, cache=self.cache, clock=self.clock)
        self.sent: list = []
        self.msgbus.register("RiskEngine.execute", self.sent.append)
        for inst in instruments:
            self.cache.add_instrument(inst)
        self.screener = Screener()
        self.trader = Trader(self)
        self.controller = UniverseController(
            self.trader, UniverseControllerConfig(venues=(VENUE,), every_seconds=60)
        )
        self.controller.register_base(self.portfolio, self.msgbus, self.cache, self.clock)
        self.positions = 0

    def scan(self, *symbols: str) -> None:
        topics.publish(
            self.controller, topics.UNIVERSE, {"venue": VENUE, "instruments": list(symbols)}
        )

    def fire(self, rule: str, symbol: str = "ETHUSDT", until: int = 600 * 10**9) -> None:
        msg = {"venue": VENUE, "instrument": symbol, "rule": rule, "until": until, "arms": []}
        topics.publish(self.controller, topics.SCREENED, msg)

    def ids(self, symbol: str) -> list[str]:
        return self.controller.desks[(VENUE, symbol)]

    def hold(self, strategy_id: str, inst=ETH) -> Position:
        self.positions += 1
        factory = OrderFactory(TRADER, StrategyId(strategy_id), self.clock)
        order = factory.market(inst.id, OrderSide.BUY, Quantity.from_str("1.00000"))
        fill = TestEventStubs.order_filled(
            order,
            inst,
            strategy_id=StrategyId(strategy_id),
            position_id=PositionId(f"P-{self.positions}"),
            last_px=Price.from_str("1000.00"),
            trade_id=TradeId(f"T-{self.positions}"),
        )
        position = Position(inst, fill)
        self.cache.add_position(position, OmsType.NETTING)
        return position

    def flatten(self, position: Position, inst=ETH) -> None:
        factory = OrderFactory(TRADER, position.strategy_id, self.clock)
        order = factory.market(inst.id, OrderSide.SELL, position.quantity)
        position.apply(
            TestEventStubs.order_filled(
                order, inst, strategy_id=position.strategy_id, position_id=position.id,
                last_px=Price.from_str("1000.00"), trade_id=TradeId(f"X-{position.id}"),
            )
        )  # fmt: skip
        self.cache.update_position(position)


def _started(node: Node) -> Node:
    node.controller.start()
    return node


def test_a_coin_entering_the_active_set_gets_a_desk_per_rule_and_clock():
    """hurst_vpin on 15m, and the three NFI versions on 5m: four desks, started, on the roster."""
    node = _started(Node())
    node.scan("ETHUSDT")
    ids = node.ids("ETHUSDT")
    assert len(ids) == 4
    assert sorted(str(s) for s in node.trader.started) == sorted(ids)
    assert roster.running(node.cache) == set(ids)


def test_a_coin_whose_instrument_is_not_loaded_gets_no_desks():
    """A desk started on a missing instrument stops itself; the controller waits a scan instead."""
    node = _started(Node(instruments=(BTC,)))
    node.scan("ETHUSDT", "BTCUSDT")
    assert (VENUE, "ETHUSDT") not in node.controller.desks
    assert (VENUE, "BTCUSDT") in node.controller.desks


def test_the_ceiling_refuses_a_coin_that_does_not_fit(monkeypatch):
    """Four desks on one coin cost 10 fifteen-minute desks; a ceiling below that adds none."""
    monkeypatch.setenv("TRADING_DESKS_PER_CORE", "1")
    monkeypatch.setattr(desks, "ceiling", lambda budget=None: 9)
    node = _started(Node())
    node.scan("ETHUSDT")
    assert node.controller.desks == {}
    monkeypatch.setattr(desks, "ceiling", lambda budget=None: 10)
    node.scan("ETHUSDT")
    assert len(node.ids("ETHUSDT")) == 4


def test_a_leaving_coin_is_barred_from_entries_and_kept_until_flat():
    node = _started(Node())
    node.scan("ETHUSDT")
    ids = node.ids("ETHUSDT")
    held = node.hold(ids[0])
    node.scan()
    desk = node.trader.held[StrategyId(ids[0])]
    assert roster.leaving(node.cache, desk.id)
    assert out_of_universe(desk, "hurst_vpin", 1)
    assert node.trader.removed == []
    node.flatten(held)
    node.controller.tend()
    assert sorted(str(s) for s in node.trader.removed) == sorted(ids)
    assert roster.running(node.cache) == set()


def test_a_desk_still_in_the_universe_is_not_barred():
    """The control for the bar: the same desk before its coin leaves enters as usual."""
    node = _started(Node())
    node.scan("ETHUSDT")
    desk = node.trader.held[StrategyId(node.ids("ETHUSDT")[0])]
    assert not out_of_universe(desk, "hurst_vpin", 1)


def test_a_coin_back_before_it_is_flat_keeps_its_desks_and_may_enter_again():
    node = _started(Node())
    node.scan("ETHUSDT")
    ids = node.ids("ETHUSDT")
    node.hold(ids[0])
    node.scan()
    node.scan("ETHUSDT")
    assert node.ids("ETHUSDT") == ids
    assert not roster.leaving(node.cache, ids[0])
    assert node.trader.removed == []


def _sweeper(node: Node) -> Sweeper:
    sweeper = Sweeper(SweeperConfig(order_id_tag="BOOK", owners=()))
    sweeper.register(
        trader_id=TRADER,
        portfolio=node.portfolio,
        msgbus=node.msgbus,
        cache=node.cache,
        clock=node.clock,
    )
    return sweeper


def test_the_sweeper_leaves_a_runtime_desk_s_position_alone_while_it_is_leaving():
    """A desk added after build is not in the sweeper's `owners`; the roster is how it knows."""
    node = _started(Node())
    node.scan("ETHUSDT")
    node.hold(node.ids("ETHUSDT")[0])
    node.scan()
    _sweeper(node).sweep()
    assert node.sent == []


def test_the_sweeper_still_closes_a_position_no_desk_owns():
    """The control: an owner neither built nor on the roster is stale and is closed."""
    node = _started(Node())
    node.hold("HurstVpin-ETHUSDT_HVP_3m_GONE")
    _sweeper(node).sweep()
    assert len(node.sent) == 1


def test_a_restart_rebuilds_the_desk_that_owns_an_open_position_as_leaving():
    """Without adoption the sweeper's first pass would close a position a scanned desk opened."""
    node = Node()
    owner = str(desks.for_symbol(VENUE, "ETHUSDT")[0].id)
    node.hold(owner)
    node.controller.start()
    assert owner in node.ids("ETHUSDT")
    assert roster.leaving(node.cache, owner)
    _sweeper(node).sweep()
    assert node.sent == []


def test_scanning_is_off_unless_the_venue_asks(monkeypatch):
    """Unset, a deploy builds what it built before: no scanned rules, no scanner, no controller,
    no instrument loading changed. The control is the same venue with the switch on."""
    from till_infinity.node import universe
    from till_infinity.risk.universe.scanner import UniverseScanner

    monkeypatch.setenv("TRADING_SYMBOLS", "ETHUSDT")
    assert desks.scanned(VENUE) == desks.SCANNED
    assert desks.symbols_of("hurst_vpin", VENUE) == ()
    assert universe.controller_config() is not None
    assert any(isinstance(a, UniverseScanner) for a in desks.actors(VENUE))
    assert desks.data_client(VENUE).instrument_provider.load_all

    monkeypatch.delenv(f"TRADING_SCAN_{VENUE}")
    assert desks.scanned(VENUE) == ()
    assert desks.symbols_of("hurst_vpin", VENUE) == ("ETHUSDT",)
    assert universe.controller_config() is None
    assert not any(isinstance(a, UniverseScanner) for a in desks.actors(VENUE))
    assert not desks.data_client(VENUE).instrument_provider.load_all


def test_a_venue_that_does_not_scan_loads_the_instruments_it_deploys(monkeypatch):
    """Nautilus's exchange adapters load nothing unless told, so a fixed-symbol desk on a
    venue that does not scan found no instrument and stopped at start. Scanning - the
    control - still loads everything; a client of ours keeps its own provider."""
    from nautilus_trader.model.identifiers import InstrumentId

    monkeypatch.setenv(f"TRADING_SYMBOLS_{VENUE}", "ETHUSDT")
    assert desks.exec_client(VENUE).instrument_provider.load_all

    monkeypatch.delenv(f"TRADING_SCAN_{VENUE}")
    want = frozenset({InstrumentId.from_str(f"ETHUSDT.{VENUE}")})
    for config in (desks.data_client(VENUE), desks.exec_client(VENUE)):
        assert not config.instrument_provider.load_all
        assert config.instrument_provider.load_ids == want

    monkeypatch.setenv("TRADING_VENUES", "DERIV")
    assert desks.data_client("DERIV").instrument_provider.load_all


def test_a_venue_running_room_loads_every_instrument_though_it_does_not_scan(monkeypatch):
    """`room` buys coins off its own screen, which no deploy list names. Loading only the
    deployed BTCUSDT left its instrument requests unanswered ("Cannot find instrument"), so a
    call it found was never placed. The control is the same deploy without `room`."""
    monkeypatch.delenv(f"TRADING_SCAN_{VENUE}")
    monkeypatch.setenv(f"TRADING_SYMBOLS_{VENUE}", "BTCUSDT")
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin room")
    for config in (desks.data_client(VENUE), desks.exec_client(VENUE)):
        assert config.instrument_provider.load_all

    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    for config in (desks.data_client(VENUE), desks.exec_client(VENUE)):
        assert not config.instrument_provider.load_all


def _mm(monkeypatch) -> Node:
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin nfi_v2 nfi_v3 nfi_v6 glft")
    monkeypatch.setenv(f"TRADING_SCAN_MM_{VENUE}", "1")
    return _started(Node())


def _mm_scan(node: Node, *symbols: str) -> None:
    topics.publish(
        node.controller,
        topics.UNIVERSE,
        {"venue": VENUE, "set": "mm", "instruments": list(symbols)},
    )


def test_the_market_makers_have_their_own_scan_set(monkeypatch):
    """`glft` is a market maker: its coins come from the mm scan, never the main one, and the
    NFI rules stay on the main one. Without the flag - the control - nothing scans for it."""
    node = _mm(monkeypatch)
    assert desks.scanned(VENUE, desks.MM) == ("glft",)
    assert "glft" not in desks.scanned(VENUE)
    assert desks.symbols_of("glft", VENUE) == ()
    node.scan("ETHUSDT")
    _mm_scan(node, "BTCUSDT")
    assert [s.split("-")[0] for s in node.ids("BTCUSDT")] == ["Glft"]
    assert len(node.ids("ETHUSDT")) == 4
    monkeypatch.delenv(f"TRADING_SCAN_MM_{VENUE}")
    assert desks.scanned(VENUE, desks.MM) == ()


def test_the_main_scan_holds_a_coin_eight_days_and_the_market_makers_one(monkeypatch):
    """The main set's NFI coins stay seated 8 days so a coin is not rotated out after one
    quiet day; the market makers still rotate daily. Each setting overrides its own default."""
    from till_infinity.node.universe import scan_config

    monkeypatch.setenv(f"TRADING_SCAN_MM_{VENUE}", "1")
    assert scan_config(VENUE).dwell_hours == 192.0
    assert scan_config(VENUE, desks.MM).dwell_hours == 24.0
    monkeypatch.setenv("TRADING_SCAN_DWELL_HOURS", "48")
    monkeypatch.setenv("TRADING_SCAN_MM_DWELL_HOURS", "6")
    assert scan_config(VENUE).dwell_hours == 48.0
    assert scan_config(VENUE, desks.MM).dwell_hours == 6.0


def test_each_scan_retires_only_its_own_coins(monkeypatch):
    """A main scan that no longer names a coin retires the main set's desks, not the market
    makers' on another coin, and the other way round."""
    node = _mm(monkeypatch)
    node.scan("ETHUSDT")
    _mm_scan(node, "BTCUSDT")
    node.scan()
    assert (VENUE, "ETHUSDT") not in node.controller.desks
    assert (VENUE, "BTCUSDT") in node.controller.desks
    _mm_scan(node)
    assert (VENUE, "BTCUSDT") not in node.controller.desks


def test_a_coin_is_one_bet_whichever_scan_names_it(monkeypatch):
    """The market makers never open on a main-set coin; a main scan naming a market maker's
    coin retires the market maker and opens its own desks on the next scan, once flat.
    Opening on a free coin is the control."""
    node = _mm(monkeypatch)
    node.scan("ETHUSDT")
    _mm_scan(node, "ETHUSDT", "BTCUSDT")
    assert len(node.ids("ETHUSDT")) == 4
    assert node.controller.sets[(VENUE, "BTCUSDT")] == "mm"
    node.scan("ETHUSDT", "BTCUSDT")
    assert (VENUE, "BTCUSDT") not in node.controller.desks
    node.scan("ETHUSDT", "BTCUSDT")
    assert node.controller.sets[(VENUE, "BTCUSDT")] == ""


def test_the_market_makers_skip_a_coin_another_desk_holds(monkeypatch):
    """A position on the coin from any other desk - room's, a leftover - keeps the market
    makers off it; the same scan with no position is the control."""
    node = _mm(monkeypatch)
    node.hold("RoomRule-000", inst=BTC)
    _mm_scan(node, "BTCUSDT", "ETHUSDT")
    assert (VENUE, "BTCUSDT") not in node.controller.desks
    assert (VENUE, "ETHUSDT") in node.controller.desks


def test_a_market_maker_s_own_leftover_does_not_bar_its_coin(monkeypatch):
    """A restart leaves the market maker's own inventory or fee dust on its coin; that is not
    another desk's bet, so it quotes there again. `..._skip_a_coin_another_desk_holds` is
    the control that a position from any other desk still bars it."""
    node = _mm(monkeypatch)
    node.hold("Glft-BTCUSDT_GLF", inst=BTC)
    built = {str(s.id) for s in desks.for_symbol(VENUE, "BTCUSDT", desks.MM)}
    assert "Glft-BTCUSDT_GLF" in built
    _mm_scan(node, "BTCUSDT")
    assert (VENUE, "BTCUSDT") in node.controller.desks


def _screened(monkeypatch) -> Node:
    monkeypatch.setenv("TRADING_SCAN_SCREEN", "1")
    return _started(Node())


def test_screened_a_seat_opens_no_nfi_desk_and_a_fired_entry_opens_that_rule_s(monkeypatch):
    """The seat opens hurst_vpin's desk only; a v3 fire opens v3's desk alone, with the
    screener's frame, on the roster. Unscreened - the first test here - the seat opens four."""
    node = _screened(monkeypatch)
    node.scan("ETHUSDT")
    assert [i.split("-")[0] for i in node.ids("ETHUSDT")] == ["HurstVpin"]
    node.fire("nfi_v3")
    (spawned,) = node.controller.spawned
    assert spawned.startswith("NfiV3-")
    assert node.trader.held[StrategyId(spawned)].frame is not None
    assert spawned in roster.running(node.cache)
    node.fire("nfi_v3")
    assert len(node.trader.started) == 2, "a running desk decides the bar itself"
    assert node.screener.spawned == 1, "the screener's hourly summary counts each spawn once"


def test_a_fire_on_a_coin_another_desk_holds_spawns_nothing(monkeypatch):
    """One bet per coin: a long held on ETH by any desk declines the fire there, and a
    screener with no warm frame spawns nothing. BTC, free and warm, is the control."""
    node = _screened(monkeypatch)
    node.hold("HurstVpin-ETHUSDT_HVP_3m")
    node.fire("nfi_v2")
    assert node.controller.spawned == {}
    node.fire("nfi_v2", "BTCUSDT")
    assert len(node.controller.spawned) == 1
    node.screener.warm = False
    node.fire("nfi_v6", "BTCUSDT")
    assert len(node.controller.spawned) == 1
    assert node.screener.spawned == 1


def test_a_spawned_desk_is_removed_once_flat_and_past_its_grace(monkeypatch):
    """Inside the grace an entry may still be on its way, so a flat desk stays; past it a
    holding desk stays, and is removed at the first tend after it is flat."""
    node = _screened(monkeypatch)
    node.fire("nfi_v2")
    (spawned,) = node.controller.spawned
    node.controller.tend()
    assert node.trader.removed == []
    held = node.hold(spawned)
    node.clock.set_time(301 * 1_000_000_000)
    node.controller.tend()
    assert node.trader.removed == []
    node.flatten(held)
    node.controller.tend()
    assert [str(s) for s in node.trader.removed] == [spawned]
    assert roster.running(node.cache) == set()


def test_a_spawned_desk_whose_coin_leaves_the_scan_takes_no_new_entry(monkeypatch):
    """It keeps its position and exits as usual, and may enter again once the coin is back;
    a coin still scanned is the control."""
    node = _screened(monkeypatch)
    node.scan("ETHUSDT", "BTCUSDT")
    node.fire("nfi_v2")
    node.fire("nfi_v2", "BTCUSDT")
    node.scan("BTCUSDT")
    leaving = {i: roster.leaving(node.cache, i) for i in node.controller.spawned}
    assert sorted(leaving.values()) == [False, True]
    eth = next(i for i in leaving if "ETHUSDT" in i)
    assert leaving[eth]
    node.scan("ETHUSDT", "BTCUSDT")
    assert not roster.leaving(node.cache, eth), "back in the scan, it may enter again"


def test_top_n_zero_is_the_main_scan_s_alone(monkeypatch):
    """`TRADING_SCAN_TOP_N=0` seats every passing coin of the main scan, and the market makers
    keep their own two. Screened, the main set claims no coin; unscreened it does."""
    from till_infinity.node.universe import scan_config

    monkeypatch.setenv("TRADING_SCAN_TOP_N", "0")
    monkeypatch.setenv(f"TRADING_SCAN_MM_{VENUE}", "1")
    monkeypatch.setenv("TRADING_STRATEGIES", "nfi_v2 nfi_v3 nfi_v6 glft")
    monkeypatch.setenv("TRADING_SCAN_RULES", "nfi_v2,nfi_v3,nfi_v6")
    assert scan_config(VENUE).top_n == 0
    assert scan_config(VENUE, desks.MM).top_n == 2
    assert scan_config(VENUE).claims
    monkeypatch.setenv("TRADING_SCAN_SCREEN", "1")
    assert not scan_config(VENUE).claims
    assert scan_config(VENUE, desks.MM).claims


def test_a_fire_delivered_after_the_next_candle_closed_spawns_nothing(monkeypatch):
    """A seeded desk decides the frame's last candle at start, so a fire must reach it inside
    the step that candle opened; one arriving at `until` would enter on a stale bar. One
    arriving before it - the control - spawns."""
    node = _screened(monkeypatch)
    node.clock.set_time(600 * 10**9)
    node.fire("nfi_v2", until=600 * 10**9)
    assert node.controller.spawned == {}
    node.fire("nfi_v2", until=600 * 10**9 + 1)
    assert len(node.controller.spawned) == 1


def test_a_restart_adopts_only_the_market_maker_that_owns_the_coin(monkeypatch):
    """`one_maker` gives ETHUSDT to `grid_mm`, but an `inventory_skew` desk from before holds
    it. The restart rebuilds that owner as leaving and not `grid_mm` beside it: two makers on
    one coin is what `one_maker` prevents. The owner being rebuilt is the control."""
    monkeypatch.setenv("TRADING_STRATEGIES", "grid_mm inventory_skew")
    monkeypatch.setenv(f"TRADING_SCAN_MM_{VENUE}", "1")
    assert [type(s).__name__ for s in desks.for_symbol(VENUE, "ETHUSDT", desks.MM)] == ["GridMm"]
    every = desks.for_symbol(VENUE, "ETHUSDT", desks.MM, every=True)
    owner = next(str(s.id) for s in every if type(s).__name__ == "InventorySkew")
    node = Node()
    node.hold(owner)
    node.controller.start()
    assert node.ids("ETHUSDT") == [owner]
    assert roster.leaving(node.cache, owner)


@pytest.mark.parametrize("seated", [True, False], ids=["still-seated", "dropped-while-down"])
def test_a_restart_keeps_a_market_maker_whose_coin_still_holds_its_seat(
    monkeypatch, tmp_path, seated
):
    """The node stopping keeps a spot maker's coin, so the restart must decide what happens
    to it. Still in the last mm scan, its desk runs and takes the coin as its stock; dropped
    while the node was down - the control - it is rebuilt leaving and sells it."""
    monkeypatch.setenv("TRADING_STRATEGIES", "grid_mm")
    monkeypatch.setenv(f"TRADING_SCAN_MM_{VENUE}", "1")
    monkeypatch.setenv("TILL_UNIVERSE_SNAPSHOT", str(tmp_path / "universe-{venue}.json"))
    names = ["ETHUSDT"] if seated else ["BTCUSDT"]
    (tmp_path / f"universe-{VENUE.lower()}-mm.json").write_text(json.dumps({"instruments": names}))
    owner = str(desks.for_symbol(VENUE, "ETHUSDT", desks.MM)[0].id)
    node = Node()
    node.hold(owner)
    node.controller.start()
    assert node.ids("ETHUSDT") == [owner]
    assert roster.leaving(node.cache, owner) is not seated
    _sweeper(node).sweep()
    assert node.sent == []


def test_a_kept_market_maker_leaves_when_the_first_scan_drops_its_coin(monkeypatch, tmp_path):
    """The snapshot can be a scan old; the first scan after the restart still retires a coin
    it no longer seats. A scan that keeps it - the control - leaves the desk running."""
    monkeypatch.setenv("TRADING_STRATEGIES", "grid_mm")
    monkeypatch.setenv(f"TRADING_SCAN_MM_{VENUE}", "1")
    monkeypatch.setenv("TILL_UNIVERSE_SNAPSHOT", str(tmp_path / "universe-{venue}.json"))
    (tmp_path / f"universe-{VENUE.lower()}-mm.json").write_text(
        json.dumps({"instruments": ["ETHUSDT"]})
    )
    owner = str(desks.for_symbol(VENUE, "ETHUSDT", desks.MM)[0].id)
    node = Node()
    node.hold(owner)
    node.controller.start()
    _mm_scan(node, "ETHUSDT")
    assert not roster.leaving(node.cache, owner)
    _mm_scan(node, "BTCUSDT")
    assert roster.leaving(node.cache, owner)


@pytest.mark.parametrize("scan", ["mm-on-seated", "mm-off"])
def test_a_market_maker_whose_scan_is_switched_off_is_rebuilt_to_sell(monkeypatch, tmp_path, scan):
    """Found in prod: with the mm scan switched off no maker was rebuilt, so its coins went to
    the sweeper. Off, the owner is rebuilt leaving, which sells through its own stock; the
    control is the mm scan on with the coin seated, which keeps it running."""
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin nfi_v2 grid_mm")
    monkeypatch.setenv(f"TRADING_SCAN_MM_{VENUE}", "1")
    monkeypatch.setenv("TILL_UNIVERSE_SNAPSHOT", str(tmp_path / "universe-{venue}.json"))
    (tmp_path / f"universe-{VENUE.lower()}-mm.json").write_text(
        json.dumps({"instruments": ["ETHUSDT"]})
    )
    owner = str(desks.for_symbol(VENUE, "ETHUSDT", desks.MM)[0].id)
    if scan == "mm-off":
        monkeypatch.setenv(f"TRADING_SCAN_MM_{VENUE}", "0")
    node = Node()
    node.hold(owner)
    node.controller.start()
    assert node.ids("ETHUSDT") == [owner]
    assert roster.leaving(node.cache, owner) is (scan == "mm-off")
    _sweeper(node).sweep()
    assert node.sent == []


def test_a_rule_taken_off_the_book_hands_its_position_to_a_desk_that_can_close_it(monkeypatch):
    """A market maker's rule gone from `TRADING_STRATEGIES` is rebuilt leaving, to sell its
    coin as a maker does. The control is a rule that is not a maker: nothing rebuilds it and
    the sweeper sends its close."""
    monkeypatch.setenv("TRADING_STRATEGIES", "nfi_v2 inventory_skew")
    monkeypatch.setenv(f"TRADING_SCAN_MM_{VENUE}", "1")
    maker = str(desks.for_symbol(VENUE, "ETHUSDT", desks.MM)[0].id)
    other = str(desks.for_symbol(VENUE, "BTCUSDT")[0].id)
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    node = Node()
    node.hold(maker)
    node.hold(other, BTC)
    node.controller.start()
    assert node.ids("ETHUSDT") == [maker]
    assert roster.leaving(node.cache, maker)
    assert (VENUE, "BTCUSDT") not in node.controller.desks
    _sweeper(node).sweep()
    assert [str(c.order.instrument_id) for c in node.sent] == [str(BTC.id)]


def _quote(node: Node, strategy_id: str, inst=BTC):
    """A maker's resting bid: an entry, which a leaving desk must cancel."""
    factory = OrderFactory(TRADER, StrategyId(strategy_id), node.clock)
    order = factory.limit(inst.id, OrderSide.BUY, Quantity.from_str("1.00000"),
                          Price.from_str("999.00"))  # fmt: skip
    node.cache.add_order(order)
    order.apply(TestEventStubs.order_submitted(order))
    order.apply(TestEventStubs.order_accepted(order))
    node.cache.update_order(order)
    return order


def test_a_market_maker_stands_aside_when_another_book_takes_its_coin(monkeypatch):
    """Carry opens on BTC, a coin the maker already quotes and no setting names. Within one
    tend the maker's bid is cancelled and its desk barred, before any scan; the maker on ETH,
    the control, keeps quoting. Without this it quoted the coin until its seat expired."""
    node = _mm(monkeypatch)
    _mm_scan(node, "ETHUSDT", "BTCUSDT")
    (btc,), (eth,) = node.ids("BTCUSDT"), node.ids("ETHUSDT")
    cancels: list = []
    node.msgbus.register("ExecEngine.execute", cancels.append)
    bid = _quote(node, btc)
    _quote(node, eth, inst=ETH)
    node.controller.tend()
    assert not roster.leaving(node.cache, StrategyId(btc))
    node.hold("Carry-BTCUSDT_CRY", inst=BTC)
    node.controller.tend()
    assert roster.leaving(node.cache, StrategyId(btc))
    assert not roster.leaving(node.cache, StrategyId(eth))
    assert [c.client_order_id for c in cancels] == [bid.client_order_id]
    assert node.controller.counts["stood_aside"] == 1


def test_a_coin_another_book_releases_is_quoted_again_at_the_next_scan(monkeypatch):
    """While carry holds BTC a scan still naming it neither keeps nor reopens the maker there;
    once carry is flat the next scan opens it again."""
    node = _mm(monkeypatch)
    _mm_scan(node, "BTCUSDT")
    carry = node.hold("Carry-BTCUSDT_CRY", inst=BTC)
    node.controller.tend()
    _mm_scan(node, "BTCUSDT")
    assert (VENUE, "BTCUSDT") not in node.controller.desks
    _mm_scan(node, "BTCUSDT")
    assert (VENUE, "BTCUSDT") not in node.controller.desks
    node.flatten(carry, inst=BTC)
    _mm_scan(node, "BTCUSDT")
    assert node.controller.sets[(VENUE, "BTCUSDT")] == "mm"
    assert not roster.leaving(node.cache, StrategyId(node.ids("BTCUSDT")[0]))


@pytest.mark.parametrize("carry", [True, False], ids=["carry_holds_it", "control"])
def test_a_restart_retires_a_kept_market_maker_whose_coin_another_book_holds(
    monkeypatch, tmp_path, carry
):
    """The deploy case: the maker's coin still holds its seat in the last mm scan, so the
    restart would keep it quoting. Carry holding the coin rebuilds it leaving instead, to sell
    its own stock; without carry - the control - it is kept."""
    monkeypatch.setenv("TRADING_STRATEGIES", "grid_mm")
    monkeypatch.setenv(f"TRADING_SCAN_MM_{VENUE}", "1")
    monkeypatch.setenv("TILL_UNIVERSE_SNAPSHOT", str(tmp_path / "universe-{venue}.json"))
    snapshot = tmp_path / f"universe-{VENUE.lower()}-mm.json"
    snapshot.write_text(json.dumps({"instruments": ["ETHUSDT"]}))
    owner = str(desks.for_symbol(VENUE, "ETHUSDT", desks.MM)[0].id)
    node = Node()
    node.hold(owner)
    if carry:
        node.hold("Carry-ETHUSDT_CRY")
    node.controller.start()
    assert node.ids("ETHUSDT") == [owner]
    assert roster.leaving(node.cache, owner) is carry
