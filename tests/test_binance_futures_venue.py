"""`BINANCEFUT`, the USDⓈ-M account beside a Binance spot venue: room's perp side reads and
trades it, and a node that does not list it builds what it built before.

Nautilus allows one execution client per venue, so Binance spot and futures are two venues;
these tests hold that the perp side reaches the second one, and that nothing else moves.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from decimal import Decimal
from types import SimpleNamespace

import pytest
from _room_kit import GaugeReplay, GaugeReplayConfig, bars, calm, coin
from nautilus_trader.adapters.binance.common.enums import BinanceAccountType
from nautilus_trader.adapters.binance.futures.execution import BinanceFuturesExecutionClient
from nautilus_trader.adapters.binance.spot.execution import BinanceSpotExecutionClient
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.enums import AccountType, OmsType, OrderSide, OrderType
from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Currency, Money, Price, Quantity
from test_room_short_book import answering
from test_room_short_orders import path

from till_infinity import venues
from till_infinity.node import desks
from till_infinity.risk.room import actors, market
from till_infinity.risk.room.market import Contract
from till_infinity.strategies import _leaves
from till_infinity.strategies.room import room as room_module
from till_infinity.strategies.room._calls import Call
from till_infinity.strategies.room._perps import is_perp, short_zone
from till_infinity.strategies.room.room import Room, RoomConfig, zone
from till_infinity.utils import topics
from till_infinity.venues.binance import settings as binance
from till_infinity.venues.binance.execution import (
    LeveringBinanceFuturesExecutionClient,
    WalletBinanceSpotExecutionClient,
)
from till_infinity.venues.bybit import settings as bybit

FUT = "BINANCEFUT"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in list(__import__("os").environ):
        if name.startswith("TRADING_"):
            monkeypatch.delenv(name, raising=False)


def _production(monkeypatch, *, futures: bool) -> None:
    """Today's Binance and Bybit settings, with or without the futures venue listed."""
    listed = "BYBIT,BINANCE" + (f",{FUT}" if futures else "")
    for key, value in {
        "TRADING_VENUES": listed,
        "TRADING_BINANCE_PRODUCT": "spot",
        "TRADING_BINANCE_ENV": "demo",
        "TRADING_BYBIT_PRODUCT": "spot,linear",
        "TRADING_STRATEGIES": "room",
        "TRADING_SYMBOLS": "frxEURUSD,R_75",
        "TRADING_SYMBOLS_BINANCE": "BTCUSDT",
        "TRADING_SYMBOLS_BYBIT": "BTCUSDT-SPOT",
    }.items():
        monkeypatch.setenv(key, value)


def _room_config(venue: str, symbol: str) -> dict:
    leaf = _leaves.BY_RULE["room"]
    return desks._config_for(leaf, venue, symbol, desks.clocks_of("room")[0], True)


# ---- the venue ----


def test_without_the_futures_venue_room_s_perps_are_where_they_were(monkeypatch):
    """Unlisted, Binance spot has no perp venue and room's perps stay `-LINEAR` on the
    room's own venue, as before; listed - the control - they are `-PERP` on BINANCEFUT."""
    _production(monkeypatch, futures=False)
    assert desks.perp_home("BINANCE") is None
    assert "perp_instrument_id" not in _room_config("BINANCE", "BTCUSDT")
    room = Room(RoomConfig(instrument_id=InstrumentId.from_str("BTCUSDT.BINANCE")))
    assert str(room._perp_id("ZKPUSDT")) == "ZKPUSDT-LINEAR.BINANCE"

    _production(monkeypatch, futures=True)
    assert desks.perp_home("BINANCE") == (FUT, "-PERP")
    given = _room_config("BINANCE", "BTCUSDT")["perp_instrument_id"]
    assert str(given) == "BTCUSDT-PERP.BINANCEFUT"
    assert "perp_instrument_id" not in _room_config("BYBIT", "BTCUSDT-SPOT")


def test_the_futures_venue_is_usdt_futures_on_binance_s_keys_and_network(monkeypatch):
    """BINANCEFUT needs no kind or product of its own: it is the `binance` kind on USD-M
    while BINANCE is spot, on BINANCE's network and key unless its own key is set."""
    _production(monkeypatch, futures=True)
    monkeypatch.setenv("TRADING_BINANCE_API_KEY", "shared-key")
    assert venues.kind(FUT) == "binance"
    data, orders = venues.for_venue(FUT)
    assert data.account_type == orders.account_type == BinanceAccountType.USDT_FUTURES
    assert str(orders.venue) == FUT
    assert orders.api_key == "shared-key"
    assert orders.environment.name == "DEMO"
    assert orders.use_reduce_only is True
    assert venues.for_venue("BINANCE")[1].account_type == BinanceAccountType.SPOT
    monkeypatch.setenv(f"TRADING_{FUT}_API_KEY", "own-key")
    assert venues.for_venue(FUT)[1].api_key == "own-key"


def test_the_futures_venue_carries_no_book_of_its_own_unless_named(monkeypatch):
    """The shared TRADING_SYMBOLS are another venue's names, so BINANCEFUT builds no desk
    from them; TRADING_SYMBOLS_BINANCEFUT - the control - does name its own."""
    _production(monkeypatch, futures=True)
    assert desks.symbols(FUT) == ()
    built = desks.build_all(desks.venues())[0]
    assert built
    assert all(str(s.config.instrument_id.venue) != FUT for s in built)
    monkeypatch.setenv(f"TRADING_SYMBOLS_{FUT}", "XAUUSDT-PERP")
    assert desks.symbols(FUT) == ("XAUUSDT-PERP",)


def test_the_futures_venue_loads_every_perp_while_room_screens_beside_it(monkeypatch):
    """Room buys coins no desk names, so its perp venue loads every instrument; with room
    not running - the control - it loads nothing up front, like any other bare venue."""
    _production(monkeypatch, futures=True)
    assert desks.exec_client(FUT).instrument_provider.load_all
    assert desks.data_client(FUT).instrument_provider.load_all
    monkeypatch.setenv("TRADING_STRATEGIES", "carry")
    assert not desks.exec_client(FUT).instrument_provider.load_all


def test_two_futures_venues_beside_one_spot_venue_are_refused(monkeypatch):
    _production(monkeypatch, futures=True)
    monkeypatch.setenv("TRADING_VENUES", f"BINANCE,{FUT},BINANCE_B")
    monkeypatch.setenv("TRADING_VENUE_KIND_BINANCE_B", "binance")
    monkeypatch.setenv("TRADING_BINANCE_B_PRODUCT", "futures")
    with pytest.raises(ValueError, match="ambiguous"):
        desks.perp_home("BINANCE")


# ---- the product, refused at start ----


@pytest.mark.parametrize("said", ["spot,linear", "perp", "futures,spot"])
def test_an_unknown_binance_product_is_refused_at_start(monkeypatch, said):
    """`spot,linear` is Bybit's word and once silently became USD-M futures; the startup
    refusal check now raises naming the variable."""
    monkeypatch.setenv("TRADING_BINANCE_PRODUCT", said)
    with pytest.raises(ValueError, match="TRADING_BINANCE_PRODUCT"):
        venues.refusal("BINANCE")


@pytest.mark.parametrize(
    ("said", "want"),
    [("spot", BinanceAccountType.SPOT), ("futures", BinanceAccountType.USDT_FUTURES)],
)
def test_spot_and_futures_start(monkeypatch, said, want):
    monkeypatch.setenv("TRADING_BINANCE_PRODUCT", said)
    assert binance.product("BINANCE") == want
    venues.refusal("BINANCE")


def test_an_unknown_bybit_product_is_refused_and_its_words_start(monkeypatch):
    monkeypatch.setenv("TRADING_BYBIT_PRODUCT", "futures")
    with pytest.raises(ValueError, match="TRADING_BYBIT_PRODUCT"):
        bybit.products("BYBIT")
    for said in ("spot", "linear", "linear,spot"):
        monkeypatch.setenv("TRADING_BYBIT_PRODUCT", said)
        assert bybit.products("BYBIT")


# ---- the perp gauges read Binance's USD-M market ----

EXCHANGE = {
    "symbols": [
        {"symbol": "ZKPUSDT", "contractType": "PERPETUAL", "status": "TRADING",
         "baseAsset": "ZKP", "marginAsset": "USDT"},
        {"symbol": "ZKPUSDC", "contractType": "PERPETUAL", "status": "TRADING",
         "baseAsset": "ZKP", "marginAsset": "USDC"},
        {"symbol": "XAUUSDT", "contractType": "TRADIFI_PERPETUAL", "status": "TRADING",
         "baseAsset": "XAU", "marginAsset": "USDT"},
    ]
}  # fmt: skip


def _fapi(asked: list[str]):
    rows = {
        "/fapi/v1/exchangeInfo": EXCHANGE,
        "/fapi/v1/ticker/24hr": [{"symbol": "ZKPUSDT", "quoteVolume": "2000000"}],
        "/fapi/v1/premiumIndex": [
            {"symbol": "ZKPUSDT", "lastFundingRate": "0.0001"},
            {"symbol": "ZKPUSDC", "lastFundingRate": "0.0001"},
        ],
        "/fapi/v1/fundingInfo": [{"symbol": "ZKPUSDC", "fundingIntervalHours": 4}],
        "/fapi/v1/ticker/bookTicker": [
            {"symbol": "ZKPUSDT", "bidPrice": "0.999", "askPrice": "1.001"}
        ],
    }

    def get(path: str):
        asked.append(path)
        if "/klines?" in path:
            return [[0, "1", "1.1", "0.9", "1.0", "10", 0, "10.0"]]
        return rows[path]

    return get


def test_the_perp_screen_beside_binance_spot_lists_binance_usdm_coins():
    """Coin perpetuals only, settled in their margin asset, funding scaled to 8 hours from a
    4-hour interval, and no leverage cap the public API does not state; the Bybit source -
    the control - is read from Bybit's own endpoints and asks no Binance path."""
    asked: list[str] = []
    screen = actors.PerpScreen(actors.GaugeConfig(source="binance_futures", pool_low=0))
    screen._get = _fapi(asked)
    read = screen.read(0)
    listed = {c["symbol"]: Contract(**c) for c in read["listed"]}
    assert set(listed) == {"ZKPUSDT", "ZKPUSDC"}
    assert (listed["ZKPUSDC"].settle, listed["ZKPUSDC"].funding8h) == ("USDC", 0.0002)
    assert listed["ZKPUSDT"].funding8h == 0.0001
    assert listed["ZKPUSDT"].spread == pytest.approx(0.002)
    assert all(c.max_leverage == 0.0 for c in listed.values())
    assert read["source"] == "binance_futures"
    assert all(p.startswith("/fapi/") for p in asked)

    bybit_screen = actors.PerpScreen(actors.GaugeConfig(source="bybit"))
    seen: list[str] = []
    bybit_screen._get = lambda p: seen.append(p) or {"result": {"list": []}}
    assert bybit_screen.read(0)["source"] == "bybit"
    assert seen
    assert all(p.startswith("/v5/") for p in seen)


def test_the_perp_sweep_beside_binance_spot_reads_usdm_klines():
    asked: list[str] = []
    sweep = actors.PerpSweep(actors.GaugeConfig(source="binance_futures"))
    rows = sweep._klines(_fapi(asked), "ZKPUSDT", 0, 0)
    assert rows == [(0, 1.1, 0.9, 1.0, 10.0)]
    assert asked[0].startswith("/fapi/v1/klines?symbol=ZKPUSDT")
    assert market.binance_klines(_fapi(spot := []), "ZKPUSDT", 0, 0)
    assert spot[0].startswith("/api/v3/klines")


# ---- room in an engine, spot on BINANCE and perps on BINANCEFUT ----


def fut(symbol: str) -> CryptoPerpetual:
    base = symbol.removesuffix("USDT")
    return CryptoPerpetual(
        instrument_id=InstrumentId(Symbol(f"{symbol}-PERP"), Venue(FUT)),
        raw_symbol=Symbol(symbol),
        base_currency=Currency.from_str(base),
        quote_currency=USDT,
        settlement_currency=USDT,
        is_inverse=False,
        price_precision=5,
        size_precision=1,
        price_increment=Price(1e-05, precision=5),
        size_increment=Quantity(0.1, precision=1),
        max_quantity=Quantity(9_000_000, precision=1),
        min_quantity=Quantity(0.1, precision=1),
        max_notional=None,
        min_notional=Money(5.0, USDT),
        max_price=Price(1000, precision=5),
        min_price=Price(1e-05, precision=5),
        margin_init=Decimal("0.1"),
        margin_maint=Decimal("0.005"),
        maker_fee=Decimal("0.0002"),
        taker_fee=Decimal("0.00055"),
        ts_event=0,
        ts_init=0,
    )


SPOT = coin("ZKPUSDT", "BINANCE")
PERP = fut("ZKPUSDT")
#: As the Binance screen lists it: no leverage cap until the venue client's brackets fill it.
LISTED = Contract("ZKPUSDT", "ZKP", "USDT", True, 2e6, 0.0, 0.0, spread=0.001)


class Probe(Room):
    """`room` acting through `act` on spot ZKP's bar `at`, and on `again` after it."""

    def __init__(self, config, act, at=2, again=None, margin_on=FUT, brackets=True):
        super().__init__(config)
        self.act, self.at, self.again, self.seen = act, at, again, 0
        self.margin_on, self.with_brackets = margin_on, brackets
        self.whys: list[str] = []
        self.after: dict = {}

    def on_start(self) -> None:
        self.cache.add(topics.margin_key(self.margin_on), b"ISOLATED_MARGIN")
        if self.with_brackets:
            self.cache.add(topics.brackets_key(FUT), json.dumps({"ZKPUSDT": [25.0, 0.01]}).encode())
        super().on_start()
        self.subscribe_bars(self._hourly(SPOT.id))
        self.subscribe_bars(self._hourly(PERP.id))

    def on_bar(self, bar) -> None:
        super().on_bar(bar)
        if bar.bar_type.instrument_id != SPOT.id:
            return
        self.seen += 1
        if self.seen == self.at:
            self.act(self, float(bar.close))
        if self.again is not None and self.seen == self.at + 3:
            self.again(self)


def run(act, monkeypatch, perps: bool = True, **probe):
    monkeypatch.setattr(room_module.sig, "publish", lambda _s, _payload: None)
    said: list[str] = []
    told = room_module.refusal
    monkeypatch.setattr(
        room_module, "refusal", lambda s, **kw: (said.append(kw["why"]), told(s, **kw))[1]
    )
    asked = answering(monkeypatch, 1.0)
    e = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    for name, account in (("BINANCE", AccountType.CASH), (FUT, AccountType.MARGIN)):
        e.add_venue(
            venue=Venue(name),
            oms_type=OmsType.NETTING,
            account_type=account,
            base_currency=None,
            starting_balances=[Money(10_000.0, USDT)],
        )
    anchor = coin("BTCUSDT", "BINANCE")
    for i in (anchor, fut("BTCUSDT"), SPOT, PERP):
        e.add_instrument(i)
    for instrument in (SPOT, PERP):
        b, q = bars(instrument, path([1.0] * 8))
        e.add_data(b)
        e.add_data(q)
    e.add_actor(GaugeReplay(GaugeReplayConfig(every_hour=calm([]), hours=8)))
    config = RoomConfig(
        instrument_id=anchor.id,
        perp_instrument_id=InstrumentId.from_str(f"BTCUSDT-PERP.{FUT}") if perps else None,
        host_gauges=False,
        manage_step="1-HOUR",
        track=("ZKPUSDT",),
    )
    p = Probe(config, act, **probe)
    e.add_strategy(p)
    e.run()
    p.books, p.said = asked, said
    return e, p


def _orders(e, instrument, side, kind=OrderType.LIMIT):
    return [
        o
        for o in e.cache.orders(instrument_id=instrument.id)
        if o.side == side and o.order_type == kind
    ]


def _short(p: Probe, px: float) -> None:
    """`_short_call` from the perp's id on, past the gates a flat test path cannot pass: the
    instrument, its book, then its book's manager."""
    call = Call(p._perp_id("ZKPUSDT"), *short_zone(px), 0.15, "scanner A2-fail", 0.5)
    if p.cache.instrument(call.instrument_id) is None:
        p.whys.append("no instrument")
        return
    contract = Contract("ZKPUSDT", "ZKP", "USDT", True, 2e6, 0.0, 25.0)
    p._on_perp_book(p.shorts, call, px, contract, 2, p.whys.append)


def test_an_a2_fail_short_reads_and_sells_the_binance_perp(monkeypatch):
    """The short side runs, its book is read off BINANCEFUT's perp, and it sells that perp in
    legs tagged with its leverage and isolated margin, nothing on spot. Without the futures
    venue - the control - the short side rests at start and the perp is not an instrument."""
    e, p = run(_short, monkeypatch)
    assert p.shorts_on
    assert p.whys == [""]
    assert set(p.books) == {str(PERP.id)}
    sells = _orders(e, PERP, OrderSide.SELL)
    assert sells
    assert all("leverage=2" in o.tags and "margin=isolated" in o.tags for o in sells)
    assert not _orders(e, SPOT, OrderSide.SELL)

    e, p = run(_short, monkeypatch, perps=False)
    assert not p.shorts_on
    assert p.whys == ["no instrument"]
    assert not _orders(e, PERP, OrderSide.SELL)


def _long(p: Probe, px: float) -> None:
    """A spot call under `auto`, with the perps list as the Binance screen publishes it."""
    now = p.clock.timestamp_ns() // 1_000_000
    p._on_perps({"listed": [asdict(LISTED)], "contracts": [], "at": now})
    p._place(Call(SPOT.id, *zone(px), 0.15, "scanner A", 1.0), px, "A")


def test_the_chooser_buys_a_binance_perp_from_the_futures_venue_s_brackets(monkeypatch):
    """Under `auto` the long goes on BINANCEFUT's perp, at a leverage its bracket allows, and
    buys no spot. Two controls choose spot instead: no brackets published (the public screen
    states no cap) and an isolated mode read on the spot venue rather than the perp venue."""
    monkeypatch.setenv("TRADING_ROOM_LONG_VENUE", "auto")
    e, p = run(_long, monkeypatch)
    legs = _orders(e, PERP, OrderSide.BUY)
    assert legs
    assert all("leverage=3" in o.tags and "margin=isolated" in o.tags for o in legs)
    assert not _orders(e, SPOT, OrderSide.BUY)
    assert p.perp_longs.holds("ZKP")
    assert p.listed["ZKP"][0].max_leverage == 25.0
    assert "venue_cheapest" in p.said

    controls = (({"brackets": False}, "venue_tier"), ({"margin_on": "BINANCE"}, "venue_margin"))
    for over, why in controls:
        e, p = run(_long, monkeypatch, **over)
        assert why in p.said
        assert not _orders(e, PERP, OrderSide.BUY)


def _both(p: Probe, px: float) -> None:
    p.whys.append(p.calls.place(Call(SPOT.id, *zone(px), 0.15, "scanner A", 1.0), px))
    _short(p, px)


def _restart(p: Probe) -> None:
    """The records lost, as a restart without the cache would lose them, then reconciled."""
    for book in (p.calls, p.shorts, p.perp_longs):
        book.trades.clear()
        book._owner.clear()
    p.calls.reconcile(theirs=is_perp)
    p.shorts.reconcile()
    p.perp_longs.reconcile()
    p.after = {name: set(getattr(p, name).trades) for name in ("calls", "shorts", "perp_longs")}


def test_a_restart_keeps_the_spot_long_and_the_perp_short_on_their_own_books(monkeypatch):
    """A spot long on BINANCE and a perp short on BINANCEFUT, both filled, are adopted back
    by the spot calls and the short side respectively, neither by the other."""
    e, p = run(_both, monkeypatch, again=_restart)
    assert p.whys == ["", ""]
    assert e.cache.positions_open(instrument_id=SPOT.id)
    assert e.cache.positions_open(instrument_id=PERP.id)
    assert p.after == {"calls": {str(SPOT.id)}, "shorts": {str(PERP.id)}, "perp_longs": set()}


# ---- the futures client sets each perp up before an entry ----


class _Account:
    """Binance's margin-type and leverage endpoints; `refuse` maps an endpoint to its error."""

    def __init__(self, refuse: dict | None = None) -> None:
        self.calls: list[tuple] = []
        self.refuse = refuse or {}

    async def set_margin_type(self, symbol, margin):
        self.calls.append(("margin", str(symbol), margin.value))
        if "margin" in self.refuse:
            raise self.refuse["margin"]

    async def set_leverage(self, symbol, level):
        self.calls.append(("leverage", str(symbol), level))
        if "leverage" in self.refuse:
            raise self.refuse["leverage"]


class _Order:
    def __init__(self, *tags: str) -> None:
        self.tags = list(tags)
        self.instrument_id = PERP.id


def _client(account: _Account):
    from till_infinity.venues.binance.execution import LeveringBinanceFuturesExecutionClient

    client = LeveringBinanceFuturesExecutionClient.__new__(LeveringBinanceFuturesExecutionClient)
    client._futures_http_account = account
    return client


def _ready(client, order) -> str:
    import asyncio

    return asyncio.run(client._readied(order))


def test_an_entry_sets_its_perp_isolated_at_its_leverage_once():
    """The first entry sets ISOLATED and 3x and goes; a second at the same settings asks
    nothing more; a new leverage - the control - is set again."""
    account = _Account()
    client = _client(account)
    assert _ready(client, _Order("margin=isolated", "leverage=3")) == ""
    assert account.calls == [("margin", "ZKPUSDT", "ISOLATED"), ("leverage", "ZKPUSDT", 3)]
    assert _ready(client, _Order("margin=isolated", "leverage=3")) == ""
    assert len(account.calls) == 2
    assert _ready(client, _Order("margin=isolated", "leverage=2")) == ""
    assert account.calls[-1] == ("leverage", "ZKPUSDT", 2)


def test_an_entry_binance_does_not_confirm_is_denied_and_already_isolated_is_confirmed():
    """A refused leverage or margin type denies the entry with the reason; Binance's -4046,
    `No need to change margin type` - the control - is a confirmation and the entry goes."""
    from nautilus_trader.adapters.binance.http.error import BinanceClientError

    def error(code: int) -> BinanceClientError:
        return BinanceClientError(400, {"code": code, "msg": "said by the test"}, {})

    isolated, portfolio = _Order("margin=isolated", "leverage=3"), _Order("margin=portfolio")
    said = _ready(_client(_Account({"leverage": error(-4028)})), _Order("leverage=3"))
    assert said.startswith("leverage 3x on ZKPUSDT not confirmed")
    said = _ready(_client(_Account({"margin": error(-4168)})), isolated)
    assert said.startswith("margin type ISOLATED on ZKPUSDT not confirmed")
    assert _ready(_client(_Account({"margin": error(-4046)})), isolated) == ""
    assert _ready(_client(_Account()), portfolio).startswith("margin mode")


def test_the_brackets_give_each_perp_its_first_tier_cap():
    from till_infinity.venues.binance.execution import brackets

    rows = [{"symbol": "ZKPUSDT", "brackets": [
        {"bracket": 2, "initialLeverage": 10, "maintMarginRatio": 0.025},
        {"bracket": 1, "initialLeverage": 25, "maintMarginRatio": 0.01},
    ]}, {"symbol": "EMPTY", "brackets": []}]  # fmt: skip
    assert brackets(rows) == {"ZKPUSDT": [25.0, 0.01]}


def test_an_alert_names_binance_for_a_perp_on_the_futures_venue():
    """`BINANCEFUT` is an account label; the alert says `Binance Perp USDT`, as a spot pair
    on BINANCE - the control - says `Binance Spot`."""
    from till_infinity.strategies import _signal

    assert _signal.where(PERP) == "Binance Perp USDT"
    assert _signal.where(SPOT) == "Binance Spot"


def test_a_set_that_fails_half_way_is_redone_whole_and_a_confirmed_one_expires(monkeypatch):
    """Margin type confirmed then leverage refused: the next entry sets both again. The
    control: a confirmed set is reused with no venue call, until `CONFIRMED_S` has passed."""
    from nautilus_trader.adapters.binance.http.error import BinanceClientError

    from till_infinity.venues.binance import execution

    account = _Account({"leverage": BinanceClientError(400, {"code": -4028, "msg": "x"}, {})})
    client = _client(account)
    order = _Order("margin=isolated", "leverage=3")
    assert _ready(client, order).startswith("leverage 3x")
    account.refuse.clear()
    assert _ready(client, order) == ""
    assert [c[0] for c in account.calls] == ["margin", "leverage", "margin", "leverage"]

    assert _ready(client, order) == ""
    assert len(account.calls) == 4
    now = execution.time.monotonic()
    monkeypatch.setattr(execution.time, "monotonic", lambda: now + execution.CONFIRMED_S + 1)
    assert _ready(client, order) == ""
    assert len(account.calls) == 6


@pytest.mark.parametrize(
    ("cls", "parent", "venue", "own"),
    [
        (
            LeveringBinanceFuturesExecutionClient, BinanceFuturesExecutionClient, "BINANCEFUT",
            "BTCUSDT-PERP.BINANCEFUT",
        ),
        (
            WalletBinanceSpotExecutionClient, BinanceSpotExecutionClient, "BINANCE",
            "BTCUSDT.BINANCE",
        ),
    ],
)  # fmt: skip
def test_fills_are_asked_only_about_this_venue_s_own_instruments(
    cls, parent, venue, own, monkeypatch
):
    """The engine asks every client for the fills of a Bybit discrepancy (CHIPUSDT-SPOT), and
    Binance answered each minute with -1121 Invalid symbol. Another venue's instrument now gets
    no request; this venue's own, and the unnamed all-instruments ask, still go."""
    asked: list = []

    async def parent_fills(self, command) -> list:
        asked.append(command.instrument_id)
        return ["fill"]

    monkeypatch.setattr(parent, "generate_fill_reports", parent_fills)
    client = SimpleNamespace(venue=Venue(venue))
    ask = lambda iid: SimpleNamespace(instrument_id=iid)  # noqa: E731
    chip = InstrumentId.from_str("CHIPUSDT-SPOT.BYBIT")
    mine = InstrumentId.from_str(own)
    assert asyncio.run(cls.generate_fill_reports(client, ask(chip))) == []
    assert asyncio.run(cls.generate_fill_reports(client, ask(mine))) == ["fill"]
    assert asyncio.run(cls.generate_fill_reports(client, ask(None))) == ["fill"]
    assert asked == [mine, None]
