"""The basket prices the book it was handed, or it judges nothing.

`BasketExit._last_price` reads `cache.quote_tick`, and a cache holds a quote
only for an instrument something subscribed. On a Deriv node nothing did: the
bar rules take bars, the contract rule takes its contracts' proposals and the
underlyings' trade ticks, and `risk/screening.py` reads quotes without asking
for them on purpose. Every position read unpriced for seven hours and the
basket stop could not have fired - the shape `basket.py` names in its own
docstring, a rule that is configured, correct and inert.
"""

from __future__ import annotations

from types import SimpleNamespace

from nautilus_trader.backtest.data_client import BacktestMarketDataClient
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import MessageBus, TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.data.engine import DataEngine
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.enums import OmsType, OrderSide
from nautilus_trader.model.events import PositionClosed, PositionOpened
from nautilus_trader.model.identifiers import ClientId, PositionId, StrategyId, TraderId
from nautilus_trader.model.position import Position
from nautilus_trader.portfolio.portfolio import Portfolio
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs

from till_infinity.risk.basket import BasketConfig, BasketExit


def _started(instruments: tuple[str, ...], watched=(), held=()) -> list[str]:
    """`on_start` on a stub, which records in `subscribed` what it subscribed.

    The pattern `tests/test_screening.py` uses: `Actor.subscribe_quote_ticks`
    needs a registered actor with a message bus behind it, and the question
    here is only which instruments it is called with.
    """
    subscribed: list[str] = []
    stub = SimpleNamespace(
        _cfg=SimpleNamespace(
            instruments=instruments,
            watched=watched,
            every_seconds=10,
            venue="DERIV",
            families=("HurstVpin",),
        ),
        subscribe_quote_ticks=lambda instrument_id: subscribed.append(str(instrument_id)),
        unsubscribe_quote_ticks=lambda instrument_id: None,
        clock=SimpleNamespace(set_timer=lambda **kwargs: None),
        log=SimpleNamespace(info=lambda message: None),
        _look=lambda event=None: None,
        msgbus=SimpleNamespace(subscribe=lambda topic, handler: None),
        cache=SimpleNamespace(positions_open=lambda: [_position(name) for name in held]),
    )
    stub._interval = lambda: BasketExit._interval(stub)
    stub._held = lambda event=None: BasketExit._held(stub, event)
    BasketExit.on_start(stub)
    stub.subscribed = subscribed
    return stub


def _position(name: str, owner: str = "Bands-1"):
    from nautilus_trader.model.identifiers import InstrumentId

    return SimpleNamespace(instrument_id=InstrumentId.from_str(name), strategy_id=owner)


def test_the_basket_subscribes_quotes_for_the_book_it_judges():
    stub = _started(("R_75.DERIV", "frxEURUSD.DERIV"))
    assert stub.subscribed == ["R_75.DERIV", "frxEURUSD.DERIV"]


def test_a_basket_given_no_instruments_subscribes_nothing():
    """The backtest path, which has no quote feed to subscribe: bars drive it
    and `every_seconds` still arms the look. Silent rather than refused, so a
    caller that does not know the book is not a node that will not start."""
    assert _started(()).subscribed == []


def test_the_book_is_configured_rather_than_read():
    """`risk` is a leaf layer - it may not import `node`, which is where the
    deployed book is known - so the instruments arrive the way the twenty-two
    limits do, projected by whoever builds the actor."""
    from till_infinity.node.config import Settings

    envelope = Settings.from_env().envelope()
    config = BasketConfig(venue="DERIV", envelope=envelope, instruments=("R_75.DERIV",))
    assert config.instruments == ("R_75.DERIV",)
    assert BasketConfig(venue="DERIV", envelope=envelope).instruments == ()


def test_the_node_hands_the_basket_the_deployed_book(monkeypatch):
    """The same list `_wanted` builds desks from, so the basket cannot be
    watching a book the node does not carry. `deployed` and not `symbols`:
    a rule that asks for its own instruments, as `deriv_binary` does, puts
    positions on them too."""
    from till_infinity.node import desks

    monkeypatch.setenv("TRADING_SYMBOLS", "R_75,frxEURUSD")
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.setenv("TRADING_VENUES", "DERIV")
    baskets = [actor for actor in desks.actors("DERIV") if type(actor).__name__ == "BasketExit"]
    assert baskets, "the node built no basket"
    assert baskets[0]._cfg.instruments == ("R_75.DERIV", "frxEURUSD.DERIV")


def test_an_instrument_no_desk_trades_is_quoted_only_once_held():
    """On MT5 every subscribed name is a poll every 0.25s, and the deployed list named 15
    instruments no desk traded: 46 bridge requests a second for nothing. Held, it is
    priced as before; one outside `deployed` held by a rule the basket does not judge
    is not quoted for it."""
    stub = _started(("R_75.DERIV",), watched=("JD75.DERIV", "R_25.DERIV"))
    assert stub.subscribed == ["R_75.DERIV"]
    held = ("JD75.DERIV", "R_75.DERIV", "R_100.DERIV")
    stub.cache.positions_open = lambda: [_position(name) for name in held]
    stub._held()
    stub._held()
    assert stub.subscribed == ["R_75.DERIV", "JD75.DERIV"]


def test_a_position_held_at_start_is_quoted_at_start():
    """Reconciliation can open a position before the actor starts; it must not wait for
    the first position event to be priced."""
    stub = _started((), watched=("JD75.DERIV",), held=("JD75.DERIV",))
    assert stub.subscribed == ["JD75.DERIV"]


def test_the_node_watches_rather_than_quotes_what_no_desk_trades(monkeypatch):
    from till_infinity.node import desks

    monkeypatch.setenv("TRADING_SYMBOLS", "R_75,frxEURUSD")
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.setenv("TRADING_SYMBOLS_FOR_HURST_VPIN", "R_75")
    monkeypatch.setenv("TRADING_VENUES", "DERIV")
    baskets = [actor for actor in desks.actors("DERIV") if type(actor).__name__ == "BasketExit"]
    assert baskets[0]._cfg.instruments == ("R_75.DERIV",)
    assert baskets[0]._cfg.watched == ("frxEURUSD.DERIV",)


BTC = TestInstrumentProvider.btcusdt_binance()
ETH = TestInstrumentProvider.ethusdt_binance()


class _Desk:
    """A basket on a real bus, cache and data engine, beside a venue that streams quotes
    only for what was subscribed - which is all a websocket venue does."""

    def __init__(self) -> None:
        from nautilus_trader.config import DataEngineConfig

        from till_infinity.node.config import Settings

        self.clock = TestClock()
        self.factories: dict[str, OrderFactory] = {}
        self.msgbus = MessageBus(trader_id=TraderId("T-1"), clock=self.clock)
        self.cache = Cache()
        for inst in (BTC, ETH):
            self.cache.add_instrument(inst)
        portfolio = Portfolio(msgbus=self.msgbus, cache=self.cache, clock=self.clock)
        self.engine = DataEngine(self.msgbus, self.cache, self.clock, DataEngineConfig())
        client = BacktestMarketDataClient(ClientId("BINANCE"), self.msgbus, self.cache, self.clock)
        self.engine.register_client(client)
        self.engine.start()
        client.start()
        self.basket = BasketExit(
            BasketConfig(
                venue="BINANCE",
                envelope=Settings.from_env().envelope(),
                component_id="BasketExit-BINANCE",
            )
        )
        self.basket.register_base(portfolio, self.msgbus, self.cache, self.clock)
        self.basket.start()

    def subscribed(self) -> set[str]:
        return {str(i) for i in self.engine.subscribed_quote_ticks()}

    def open(self, inst, pid: str, entry: float, stop: float, owner: str = "Room-1"):
        factory = self.factories.setdefault(
            owner, OrderFactory(TraderId("T-1"), StrategyId(owner), self.clock)
        )
        order = factory.market(inst.id, OrderSide.BUY, inst.make_qty(1.0))
        fill = TestEventStubs.order_filled(
            order, inst, position_id=PositionId(pid), last_px=inst.make_price(entry)
        )
        position = Position(inst, fill)
        self.cache.add_position(position, OmsType.HEDGING)
        leg = factory.stop_market(
            inst.id, OrderSide.SELL, inst.make_qty(1.0), inst.make_price(stop), reduce_only=True
        )
        self.cache.add_order(leg, PositionId(pid))
        leg.apply(TestEventStubs.order_submitted(leg))
        leg.apply(TestEventStubs.order_accepted(leg))
        self.cache.update_order(leg)
        event = PositionOpened.create(position, fill, UUID4(), 0)
        self.msgbus.publish(f"events.position.{owner}", event)
        return position, factory

    def close(self, inst, position, factory) -> None:
        order = factory.market(inst.id, OrderSide.SELL, inst.make_qty(1.0))
        fill = TestEventStubs.order_filled(
            order, inst, position_id=position.id, last_px=inst.make_price(100.0)
        )
        position.apply(fill)
        self.cache.update_position(position)
        event = PositionClosed.create(position, fill, UUID4(), 0)
        self.msgbus.publish(f"events.position.{position.strategy_id}", event)

    def stream(self, inst, bid: float) -> None:
        """One quote from the venue, if the instrument is subscribed; silence otherwise."""
        if str(inst.id) in self.subscribed():
            self.engine.process(
                QuoteTick(
                    inst.id,
                    inst.make_price(bid),
                    inst.make_price(bid + 1.0),
                    inst.make_qty(1.0),
                    inst.make_qty(1.0),
                    0,
                    0,
                )
            )


def test_a_position_opened_after_start_on_an_unsubscribed_coin_is_priced():
    """`room` trades coins its scan picks, which are in neither `instruments` nor `watched`.
    Unquoted, each new position read "have not quoted" until its first 15-minute bar
    closed, and the basket judged the book without it. Control: a coin the venue streams
    nothing for stays unpriced, counted, and is never given a price."""
    desk = _Desk()
    assert desk.subscribed() == set()
    desk.open(BTC, "R-1", entry=100.0, stop=90.0)
    desk.open(ETH, "R-2", entry=100.0, stop=90.0)
    assert desk.subscribed() == {str(BTC.id), str(ETH.id)}
    desk.stream(BTC, 105.0)
    desk.basket._look()
    assert desk.basket.unpriced == 1, "ETH has had no quote: it must read unpriced"
    desk.stream(ETH, 95.0)
    desk.basket._look()
    assert desk.basket.unpriced == 0


def test_a_closed_position_gives_its_quote_stream_back():
    """A scanned coin rotates out; held open forever its stream would outlive the trade,
    and a venue meters streams. Control: a coin still held elsewhere keeps its stream."""
    desk = _Desk()
    btc, factory = desk.open(BTC, "R-1", entry=100.0, stop=90.0)
    desk.open(ETH, "R-2", entry=100.0, stop=90.0)
    desk.close(BTC, btc, factory)
    assert desk.subscribed() == {str(ETH.id)}


def test_a_rule_the_basket_does_not_judge_is_not_quoted_for_it():
    """The basket judges stopped families only; a market maker's inventory is not its book."""
    desk = _Desk()
    desk.open(BTC, "M-1", entry=100.0, stop=90.0, owner="GridMm-1")
    assert desk.subscribed() == set()
