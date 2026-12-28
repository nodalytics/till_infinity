"""USDC- and BTC-quoted pairs: the universe, sizing, funding and one bet a base.

A BTC pair's turnover, depth and risk are in BTC. Compared against a bound written in
USD, 1,000 BTC reads as 1,000 dollars: the scale bug these tests are for. Each gate
here has a control that it lets through, and the default `USDT` keeps the old universe.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import TestClock
from nautilus_trader.model.currencies import BTC, ETH, USDC, USDT
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.enums import AccountType, OrderSide
from nautilus_trader.model.identifiers import InstrumentId, StrategyId, Symbol
from nautilus_trader.model.instruments import CurrencyPair
from nautilus_trader.model.objects import Money, Price, Quantity
from nautilus_trader.test_kit.stubs.execution import TestExecStubs

from till_infinity.node import universe as node_universe
from till_infinity.risk.exposure import feed_of_id, legs
from till_infinity.risk.overlap import holder
from till_infinity.risk.universe import rates
from till_infinity.risk.universe.markets import Listing, Ticker
from till_infinity.risk.universe.owned import coin
from till_infinity.risk.universe.screen import Filters, first, rank, usd_rates
from till_infinity.strategies import _book, _sizing
from till_infinity.strategies import _signal as sig
from till_infinity.utils import pairs
from till_infinity.venues.binance.symbols import feed_of_symbol as binance_feed
from till_infinity.venues.bybit.symbols import feed_of_symbol as bybit_feed

ALL = Filters(quotes=("USDT", "USDC", "BTC"))
#: BTC at 50,000 USDT, so 1 BTC of turnover is $50,000.
BTC_USD = 50_000.0


def _l(symbol: str, base: str, quote: str) -> Listing:
    return Listing(symbol=symbol, base=base, quote=quote, trading=True)


def _t(symbol: str, turnover: float, px: float = 100.0) -> Ticker:
    return Ticker(symbol, px * 0.9999, px * 1.0001, px, turnover, bid_size=50, ask_size=50)


BTCUSDT = _t("BTCUSDT", 9e7, BTC_USD)


def _why(listing: Listing, ticker: Ticker, f: Filters = ALL, also=(BTCUSDT,)) -> str:
    return first([listing], [ticker, *also], f)[0].why


class TestVolumeBoundsAreInDollars:
    def test_a_btc_pair_with_a_big_btc_volume_is_over_the_dollar_ceiling(self) -> None:
        """1,000 BTC a day is $50M, over the $15M ceiling. Read raw it is 1,000, under the
        $300k floor: the same pair would fail the opposite bound."""
        assert _why(_l("ETHBTC", "ETH", "BTC"), _t("ETHBTC", 1_000.0, 0.04)) == "turnover_high"

    def test_the_control_btc_pair_inside_the_dollar_range_passes(self) -> None:
        """100 BTC is $5M: inside [300k, 15M). Without it the case above could refuse all BTC."""
        assert _why(_l("ETHBTC", "ETH", "BTC"), _t("ETHBTC", 100.0, 0.04)) == ""

    def test_a_btc_pair_with_no_btc_price_is_not_guessed(self) -> None:
        """No BTCUSDT ticker, no rate: `no_rate`, never a raw BTC figure read as dollars."""
        assert _why(_l("ETHBTC", "ETH", "BTC"), _t("ETHBTC", 100.0, 0.04), also=()) == "no_rate"

    def test_the_book_depth_floor_is_in_dollars_too(self) -> None:
        """50 coins at 0.0004 BTC is 0.02 BTC, $1,000: over a $500 floor, under it read raw."""
        thin = Filters(quotes=("BTC",), min_top_quote=500.0)
        assert _why(_l("XBTC", "X", "BTC"), _t("XBTC", 100.0, 0.0004), thin) == ""
        assert _why(_l("XBTC", "X", "BTC"), _t("XBTC", 100.0, 0.00004), thin) == "top_thin"

    def test_usdc_is_read_at_its_usdt_price_and_is_one_without_it(self) -> None:
        assert usd_rates([_t("USDCUSDT", 1e8, 0.999)], ("USDC",))["USDC"] == pytest.approx(0.999)
        assert usd_rates([], ("USDC", "BTC")) == {"USDT": 1.0, "USDC": 1.0}


class TestTheDefaultChangesNothing:
    #: Captured from the scan before other quotes existed, on the same fixture.
    GOLDEN = (
        ("SOLUSDT", "", 2, 5000000.0),
        ("ETHUSDT", "", 1, 9000000.0),
        ("ARBUSDT", "", 3, 1000000.0),
        ("ETHBTC", "quote", 0, None),
        ("SOLUSDC", "quote", 0, None),
        ("XRPBTC", "quote", 0, None),
        ("BTCUSDT", "turnover_high", 0, 90000000.0),
        ("USDCUSDT", "stablecoin", 0, 20000000.0),
        ("TINYUSDT", "turnover_low", 0, 100000.0),
    )

    @staticmethod
    def _book():
        listings = [
            _l("SOLUSDT", "SOL", "USDT"),
            _l("ETHUSDT", "ETH", "USDT"),
            _l("ARBUSDT", "ARB", "USDT"),
            _l("ETHBTC", "ETH", "BTC"),
            _l("SOLUSDC", "SOL", "USDC"),
            _l("XRPBTC", "XRP", "BTC"),
            _l("BTCUSDT", "BTC", "USDT"),
            _l("USDCUSDT", "USDC", "USDT"),
            _l("TINYUSDT", "TINY", "USDT"),
        ]
        tickers = [
            _t("SOLUSDT", 5e6),
            _t("ETHUSDT", 9e6),
            _t("ARBUSDT", 1e6),
            _t("ETHBTC", 100.0, 0.03),
            _t("SOLUSDC", 8e6),
            _t("XRPBTC", 50.0, 2e-5),
            BTCUSDT,
            _t("USDCUSDT", 2e7, 1.0),
            _t("TINYUSDT", 1e5),
        ]
        return listings, tickers

    def test_the_usdt_universe_is_the_one_before_other_quotes(self) -> None:
        """Ranks, reasons and USDT turnovers as before; other quotes' turnovers now read in
        dollars, which only the API row shows."""
        coins = first(*self._book(), Filters())
        rank(coins)
        got = [(c.symbol, c.why, c.rank, c.turnover) for c in coins]
        assert [g[:3] for g in got] == [g[:3] for g in self.GOLDEN]
        assert [g[3] for g in got if g[1] != "quote"] == [
            g[3] for g in self.GOLDEN if g[1] != "quote"
        ]

    def test_with_every_quote_the_same_book_seats_the_other_quotes(self) -> None:
        """The control: the golden universe is not one that could not change."""
        coins = first(*self._book(), ALL)
        passed = [c.symbol for c in rank(coins)]
        assert "XRPBTC" in passed
        assert "SOLUSDT" not in passed

    def test_the_setting_defaults_to_usdt_and_the_market_makers_may_differ(
        self, monkeypatch
    ) -> None:
        for name in ("TRADING_SCAN_QUOTES", "TRADING_SCAN_QUOTE", "TRADING_SCAN_MM_QUOTES"):
            monkeypatch.delenv(name, raising=False)
        assert node_universe.quotes() == ("USDT",)
        monkeypatch.setenv("TRADING_SCAN_QUOTES", "usdt, USDC,BTC")
        monkeypatch.setenv("TRADING_SCAN_MM_QUOTES", "USDT")
        assert node_universe.quotes() == ("USDT", "USDC", "BTC")
        assert node_universe.quotes("mm") == ("USDT",)

    def test_a_quote_nothing_can_price_is_refused_at_start(self) -> None:
        with pytest.raises(ValueError, match="EUR"):
            pairs.parse("USDT,EUR")


class TestOneBetABase:
    def test_the_more_traded_quote_of_a_base_keeps_the_seat(self) -> None:
        """ETHBTC at 150 BTC ($7.5M) outranks ETHUSDT at $5M; ETHUSDT is `same_base`."""
        listings = [_l("ETHUSDT", "ETH", "USDT"), _l("ETHBTC", "ETH", "BTC")]
        listings.append(_l("SOLUSDT", "SOL", "USDT"))
        tickers = [_t("ETHUSDT", 5e6), _t("ETHBTC", 150.0, 0.04), _t("SOLUSDT", 1e6), BTCUSDT]
        coins = first(listings, tickers, ALL)
        assert [c.symbol for c in rank(coins)] == ["ETHBTC", "SOLUSDT"]
        assert {c.symbol: c.why for c in coins}["ETHUSDT"] == "same_base"

    def test_one_base_in_one_quote_is_never_deduped(self) -> None:
        """The control: two listings of SOL in USDT (a perp and a future) are not two quotes."""
        listings = [_l("SOLUSDT", "SOL", "USDT"), _l("SOLUSDT-27MAR26", "SOL", "USDT")]
        coins = first(listings, [_t("SOLUSDT", 5e6), _t("SOLUSDT-27MAR26", 4e6)], ALL)
        assert len(rank(coins)) == 2

    def test_an_entry_on_one_quote_holds_the_base_in_the_others(self) -> None:
        """A working ETHUSDT buy is the long ETH bet: ETHBTC's long waits. Selling ETHBTC,
        and buying SOLBTC, are other bets."""
        cache = Cache()
        eth = _pair("ETHUSDT", ETH, USDT, 2)
        cache.add_instrument(eth)
        order = TestExecStubs.limit_order(
            eth, OrderSide.BUY, strategy_id=StrategyId("Probe-ETHUSDT_A")
        )
        cache.add_order(order)
        assert holder(cache, InstrumentId.from_str("ETHBTC.BINANCE"), 1) == "Probe-ETHUSDT_A"
        assert holder(cache, InstrumentId.from_str("ETHBTC.BINANCE"), -1) is None
        assert holder(cache, InstrumentId.from_str("SOLBTC.BINANCE"), 1) is None

    def test_a_coin_is_its_base_across_quotes_and_products(self) -> None:
        assert {coin(s) for s in ("ETHUSDT-SPOT.BYBIT", "ETHBTC-SPOT", "ETHPERP-LINEAR")} == {"ETH"}


class TestSymbolsAndFeeds:
    @pytest.mark.parametrize(
        ("symbol", "base", "quote"),
        [
            ("XUSDC", "X", "USDC"),
            ("XBTC", "X", "BTC"),
            ("XUSDC-SPOT", "X", "USDC"),
            ("XBTC-SPOT", "X", "BTC"),
            ("XUSDC-PERP", "X", "USDC"),
            ("XPERP-LINEAR", "X", "USDC"),
            ("ETHBTCUSDT-LINEAR", "ETHBTC", "USDT"),
            ("PERPUSDT", "PERP", "USDT"),
        ],
    )
    def test_a_symbol_splits_into_its_base_and_quote(self, symbol, base, quote) -> None:
        assert pairs.split(symbol) == (base, quote)

    @pytest.mark.parametrize(
        "start",
        [f"{s}{p}" for s in ("XUSDT", "XUSDC", "XBTC") for p in ("", "-SPOT", "-PERP")]
        + ["XUSDT-LINEAR", "XPERP-LINEAR", "XBTC-LINEAR"],
    )
    def test_a_symbol_round_trips_through_its_siblings(self, start) -> None:
        """Each sibling splits to the same base, and naming its own siblings returns the start.
        On Bybit linear the USDC sibling is `XPERP`, the name the venue lists."""
        assert len(pairs.siblings(start)) == 2
        for other in pairs.siblings(start):
            assert pairs.split(other)[0] == "X"
            assert start in pairs.siblings(other)

    @pytest.mark.parametrize("feed_of", [bybit_feed, binance_feed])
    def test_feed_names_read_usdc_as_dollars_and_keep_btc(self, feed_of) -> None:
        """XUSDC is the dollar market `xusd`, as XUSDT is; XBTC is its own market `xbtc`."""
        assert feed_of("XUSDC") == feed_of("XUSDT") == "xusd"
        assert feed_of("XBTC") == "xbtc"

    def test_bybit_names_a_usdc_perpetual_without_a_quote(self) -> None:
        assert bybit_feed("BTCPERP-LINEAR") == "btcusd"

    def test_a_btc_long_is_short_btc_in_the_exposure(self) -> None:
        """+ETH -BTC; the control is a USDC pair, which loads the dollar leg."""
        assert legs(feed_of_id("ETHBTC-SPOT.BYBIT")) == ("ETH", "BTC")
        assert legs(feed_of_id("ETHUSDC.BINANCE")) == ("ETH", "USD")


def _pair(symbol: str, base, quote, digits: int, venue: str = "BINANCE") -> CurrencyPair:
    return CurrencyPair(
        instrument_id=InstrumentId.from_str(f"{symbol}.{venue}"),
        raw_symbol=Symbol(symbol),
        base_currency=base,
        quote_currency=quote,
        price_precision=digits,
        size_precision=4,
        price_increment=Price(10**-digits, digits),
        size_increment=Quantity.from_str("0.0001"),
        lot_size=None,
        max_quantity=Quantity.from_str("10000"),
        min_quantity=Quantity.from_str("0.0001"),
        max_notional=None,
        min_notional=None,
        max_price=None,
        min_price=None,
        margin_init=Decimal(0),
        margin_maint=Decimal(0),
        maker_fee=Decimal("0.001"),
        taker_fee=Decimal("0.001"),
        ts_event=0,
        ts_init=0,
    )


class _Account:
    type = AccountType.CASH

    def __init__(self, free: dict) -> None:
        self.free = free

    def balance_free(self, currency):
        amount = self.free.get(currency.code)
        return None if amount is None else Money(amount, currency)


class _Log:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def info(self, line: str) -> None:
        self.lines.append(line)


def _desk(instrument, free: dict, *, btc_usd: float | None = BTC_USD, cap: float = 0.0):
    """What `quantity_for` reads of a rule: risk 1% of the account, sized on spot."""
    cache = Cache()
    cache.add_instrument(instrument)
    if btc_usd is not None:
        btc = _pair("BTCUSDT", BTC, USDT, 2)
        cache.add_instrument(btc)
        px = btc.make_price(btc_usd)
        size = btc.make_qty(1)
        cache.add_quote_tick(QuoteTick(btc.id, px, px, size, size, 0, 0))
    return SimpleNamespace(
        id=StrategyId("Probe-X_A"),
        config=SimpleNamespace(
            instrument_id=instrument.id, risk=0.01, allocation=1.0, max_risk_money=cap
        ),
        instrument=instrument,
        cache=cache,
        clock=TestClock(),
        portfolio=SimpleNamespace(account=lambda venue: _Account(free)),
        log=_Log(),
        msgbus=None,
        counts={},
    )


ETHUSDT = _pair("ETHUSDT", ETH, USDT, 2)
ETHBTC = _pair("ETHBTC", ETH, BTC, 6)
#: The same $100 stop on both: 100 USDT, and 0.002 BTC at 50,000.
WALLET = {"USDT": 10_000.0, "BTC": 1.0}


@pytest.fixture(autouse=True)
def _whole_balance(monkeypatch):
    """The entry-share cap off, so the size is the stop's and not the cash's."""
    monkeypatch.setenv("TRADING_SPOT_MAX_ENTRY_SHARE", "1")


class TestSizingRisksTheSameDollars:
    def test_eth_in_btc_risks_what_eth_in_usdt_risks(self) -> None:
        """1% of 10,000 USDT over a $100 stop is 1 ETH either way. Sized off the free BTC
        unconverted it would be 1% of 1 BTC over 0.002 BTC: 5 ETH, $500 at risk."""
        usdt = _sizing.quantity_for(_desk(ETHUSDT, WALLET), 100.0, price=2000.0)
        btc = _sizing.quantity_for(_desk(ETHBTC, WALLET), 0.002, price=0.04)
        assert usdt.as_double() == btc.as_double() == 1.0

    def test_the_dollar_cap_binds_a_btc_pair_in_dollars(self) -> None:
        """A $50 cap halves both. Compared to BTC units, 50 would be no cap at all."""
        usdt = _sizing.quantity_for(_desk(ETHUSDT, WALLET, cap=50.0), 100.0, price=2000.0)
        btc = _sizing.quantity_for(_desk(ETHBTC, WALLET, cap=50.0), 0.002, price=0.04)
        assert usdt.as_double() == btc.as_double() == 0.5

    def test_a_btc_pair_with_no_btc_price_stands_aside(self) -> None:
        desk = _desk(ETHBTC, WALLET, btc_usd=None)
        assert _sizing.quantity_for(desk, 0.002, price=0.04) is None
        assert desk.counts == {"no_usd_rate": 1}

    def test_the_last_scan_s_rate_serves_when_no_feed_does(self) -> None:
        """The control for the case above: the scanner's cached rate sizes it."""
        desk = _desk(ETHBTC, WALLET, btc_usd=None)
        rates.write(desk.cache, "BINANCE", {"BTC": BTC_USD}, 0.0)
        assert _sizing.quantity_for(desk, 0.002, price=0.04).as_double() == 1.0


class TestAnUnfundedQuoteStandsAside:
    def test_no_btc_in_the_wallet_is_quote_unfunded(self) -> None:
        """Logged and counted, and nothing converted to fund it."""
        desk = _desk(ETHBTC, {"USDT": 10_000.0, "BTC": 0.0})
        assert _sizing.quantity_for(desk, 0.002, price=0.04) is None
        assert desk.counts == {"quote_unfunded": 1}
        assert any("quote_unfunded" in line for line in desk.log.lines)

    def test_an_empty_wallet_is_quote_unfunded_and_not_a_missing_equity(self) -> None:
        """No USDT to size from and no BTC either: the reason names the quote."""
        desk = _desk(ETHBTC, {"USDT": 0.0, "BTC": 0.0})
        assert _sizing.quantity_for(desk, 0.002, price=0.04) is None
        assert desk.counts == {"quote_unfunded": 1}

    def test_too_little_btc_to_buy_a_lot_is_quote_unfunded(self) -> None:
        desk = _desk(ETHBTC, {"USDT": 10_000.0, "BTC": 0.000001})
        assert _sizing.quantity_for(desk, 0.002, price=0.04) is None
        assert desk.counts == {"quote_unfunded": 1}

    def test_a_funded_btc_pair_is_sized_and_not_counted(self) -> None:
        """The control: the same desk with BTC to spend."""
        desk = _desk(ETHBTC, WALLET)
        assert _sizing.quantity_for(desk, 0.002, price=0.04) is not None
        assert desk.counts == {}

    def test_a_usdt_pair_keeps_its_old_path(self) -> None:
        """An empty USDT wallet sizes nothing, as before, and counts no new reason."""
        desk = _desk(ETHUSDT, {"USDT": 0.0})
        assert _sizing.quantity_for(desk, 100.0, price=2000.0) is None
        assert desk.counts == {}


class TestSignalsNameTheRealPair:
    def test_a_btc_pair_prints_its_quote_and_its_own_precision(self) -> None:
        assert sig.pair(ETHBTC) == "ETH/BTC"
        assert sig.price(ETHBTC, 0.0412345678) == "0.041235"
        assert sig.pair(_pair("ETHUSDC", ETH, USDC, 2)) == "ETH/USDC"

    def test_a_btc_book_s_depth_reads_in_dollars(self) -> None:
        """10 ETH at 0.04 BTC is 0.4 BTC, $20,000; at `usd` 1, the control, it is 0."""
        bids, asks = [(0.04, 10.0)], [(0.0401, 10.0)]
        assert _book.book_view(bids, asks, 0.04, BTC_USD)["bid_usd_2pct"] == 20_000
        assert _book.book_view(bids, asks, 0.04)["bid_usd_2pct"] == 0


class TestTheMarketMakersKeepOffATakenBase:
    def test_a_sibling_of_a_coin_the_main_set_holds_is_not_seated(self, tmp_path) -> None:
        """Main holds ETHUSDT; ETHBTC, `same_base` behind it, must not rank back in once
        ETHUSDT is `taken`. SOLBTC, the control, is seated, and the scan's rates are cached."""
        from nautilus_trader.common.component import MessageBus
        from nautilus_trader.model.identifiers import TraderId
        from nautilus_trader.portfolio.portfolio import Portfolio

        from till_infinity.risk.universe.scanner import ScanConfig, UniverseScanner
        from till_infinity.risk.universe.sweep import Sweep

        listings = [_l("ETHUSDT", "ETH", "USDT"), _l("ETHBTC", "ETH", "BTC")]
        listings.append(_l("SOLBTC", "SOL", "BTC"))
        tickers = [_t("ETHUSDT", 9e6), _t("ETHBTC", 100.0, 0.04), _t("SOLBTC", 50.0), BTCUSDT]
        coins = first(listings, tickers, ALL)
        done = Sweep(0.0, 0.0, 0, 0, coins, rank(coins), rates=usd_rates(tickers, ALL.quotes))
        config = ScanConfig(
            venue="BINANCE", kind="binance", set="mm", top_n=5, quotes=ALL.quotes,
            snapshot=str(tmp_path / "u-{venue}.json"), component_id="UniverseScanner-BINANCE-MM",
        )  # fmt: skip
        scanner = UniverseScanner(config)
        clock = TestClock()
        bus = MessageBus(trader_id=TraderId("TESTER-001"), clock=clock)
        cache = Cache(database=None)
        scanner.register_base(Portfolio(msgbus=bus, cache=cache, clock=clock), bus, cache, clock)
        scanner._main({"venue": "BINANCE", "set": "", "instruments": ["ETHUSDT"]})
        assert scanner.publish_scan(done)["instruments"] == ["SOLBTC"]
        assert {c.symbol: c.why for c in coins}["ETHBTC"] == "taken"
        assert rates.read(cache, "BINANCE", 0.0)["BTC"] == pytest.approx(BTC_USD)


class TestBybitReadsBackUsdcPerpetualOrders:
    @staticmethod
    def _settle(code: str) -> tuple[str, ...]:
        from till_infinity.venues.bybit.execution import settle_coins

        order = SimpleNamespace(instrument_id="X")
        instrument = SimpleNamespace(settlement_currency=SimpleNamespace(code=code))
        return settle_coins(
            SimpleNamespace(orders=lambda: [order], instrument=lambda _: instrument)
        )

    def test_an_order_on_a_usdc_perpetual_adds_the_usdc_query(self) -> None:
        """Linear lists no order without a settle coin, so USDT alone never sees it."""
        assert self._settle("USDC") == ("USDT", "USDC")

    def test_usdt_orders_alone_keep_the_one_query(self) -> None:
        """The control: a USDT book sends what it sent before."""
        assert self._settle("USDT") == ("USDT",)
