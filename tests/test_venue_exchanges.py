"""The six exchange venues: one vocabulary, and one spelling of a feed name.

Nautilus ships the client for each, so what is tested here is the part that is
ours. Two things can go wrong silently and both are expensive:

A **feed name that disagrees across venues** makes one rule read as two
instruments, so a measurement taken on one venue cannot be matched to an order
on another. Kraken calls bitcoin `XBT`, Bybit lists Tether Gold as `XAUT`
beside real gold, and Binance quotes natural gas as `NATGASUSDT` where the
book and `research/harness/deriv_specs.json` both say `ngas`.

A **network chosen by inference** places real orders with a testnet key. Each
adapter spells the choice differently - LIVE/DEMO, MAINNET/TESTNET - so
`_settings.network` gives all six the same three words and translates once.
"""

from __future__ import annotations

import importlib

import pytest

from till_infinity.venues import _registry as registry
from till_infinity.venues._settings import WORDS, network, setting

EXCHANGES = ("binance", "bybit", "okx", "kraken", "hyperliquid", "dydx")


def _mod(kind: str, part: str):
    return importlib.import_module(f"till_infinity.venues.{kind}.{part}")


class TestTheyAreAllReachable:
    def test_every_exchange_is_registered(self) -> None:
        # A package in no table can never load, which is this repo's recurring bug.
        for kind in EXCHANGES:
            assert kind in registry.BY_KIND, f"{kind} is written and unreachable"

    def test_every_registered_path_resolves(self) -> None:
        for kind in EXCHANGES:
            venue = registry.BY_KIND[kind]
            assert venue.data_factory() is not None
            assert venue.exec_factory() is not None, f"{kind} names no order half"
            assert callable(venue.config_builder())
            assert callable(venue.feed_of())

    def test_both_halves_are_built_without_any_credential(self, monkeypatch) -> None:
        # A node must come up on public data before a key exists; a config that
        # raises without one cannot be registered at all.
        for name in list(__import__("os").environ):
            if name.startswith("TRADING_"):
                monkeypatch.delenv(name, raising=False)
        for kind in EXCHANGES:
            data, execution = registry.BY_KIND[kind].config_builder()(kind.upper())
            assert data is not None, kind
            assert execution is not None, kind


class TestOneVocabulary:
    def test_all_six_take_the_same_three_words(self, monkeypatch) -> None:
        for kind in EXCHANGES:
            table = _mod(kind, "settings").WHERE
            for word in WORDS:
                assert word in table, f"{kind} does not accept {word!r}"

    def test_live_is_the_default_and_an_unknown_word_does_not_raise(self, monkeypatch) -> None:
        for kind in EXCHANGES:
            settings = _mod(kind, "settings")
            monkeypatch.delenv(f"TRADING_{kind.upper()}_ENV", raising=False)
            live = settings._where(kind.upper())
            assert live == settings.WHERE["live"], kind
            monkeypatch.setenv(f"TRADING_{kind.upper()}_ENV", "nonsense")
            assert settings._where(kind.upper()) == live, f"{kind} moved off live on a typo"

    def test_a_word_actually_selects_the_other_network(self, monkeypatch) -> None:
        for kind in EXCHANGES:
            settings = _mod(kind, "settings")
            monkeypatch.setenv(f"TRADING_{kind.upper()}_ENV", "testnet")
            assert settings._where(kind.upper()) == settings.WHERE["testnet"], kind

    def test_a_venue_suffixed_variable_wins(self, monkeypatch) -> None:
        monkeypatch.setenv("TRADING_X_KEY", "bare")
        monkeypatch.setenv("TRADING_X_KEY_BINANCE", "suffixed")
        assert setting("TRADING_X_KEY", "binance") == "suffixed"
        assert setting("TRADING_X_KEY", "okx") == "bare"
        assert setting("TRADING_MISSING", "okx", "fallback") == "fallback"

    def test_network_falls_back_rather_than_raising(self) -> None:
        assert network("okx", "TRADING_NOT_SET", {"live": 1}, 1) == 1


class TestOneSpellingOfAFeed:
    @pytest.mark.parametrize(
        ("kind", "symbol", "feed"),
        [
            # The same market, named the same on every venue that lists it.
            ("binance", "XAUUSDT", "xauusd"),
            ("bybit", "XAUUSDT", "xauusd"),
            ("binance", "XAGUSDT", "xagusd"),
            ("binance", "BTCUSDT", "btcusd"),
            ("bybit", "BTCUSDT", "btcusd"),
            ("okx", "BTC-USDT-SWAP", "btcusd"),
            ("okx", "BTC-USDT", "btcusd"),
            ("kraken", "PI_XBTUSD", "btcusd"),
            ("kraken", "XBT/USD", "btcusd"),
            ("hyperliquid", "BTC", "btcusd"),
            ("dydx", "BTC-USD", "btcusd"),
            # FX is doubly quoted on Bybit: EURUSD settled in USDT.
            ("bybit", "EURUSDUSDT", "eurusd"),
            ("bybit", "GBPUSDUSDT", "gbpusd"),
            ("bybit", "USDJPYUSDT", "usdjpy"),
            # The ones a generic derivation gets wrong.
            ("binance", "NATGASUSDT", "ngas"),
            ("binance", "CLUSDT", "wti"),
            ("binance", "BZUSDT", "brent"),
        ],
    )
    def test_a_symbol_becomes_the_feed_the_rules_key_on(self, kind, symbol, feed) -> None:
        assert _mod(kind, "symbols").feed_of_symbol(symbol) == feed

    def test_bitcoin_is_one_feed_across_every_venue_that_lists_it(self) -> None:
        # The whole point: a measurement on one venue is nameable on another.
        got = {
            _mod("binance", "symbols").feed_of_symbol("BTCUSDT"),
            _mod("bybit", "symbols").feed_of_symbol("BTCUSDT"),
            _mod("okx", "symbols").feed_of_symbol("BTC-USDT-SWAP"),
            _mod("kraken", "symbols").feed_of_symbol("PI_XBTUSD"),
            _mod("hyperliquid", "symbols").feed_of_symbol("BTC"),
            _mod("dydx", "symbols").feed_of_symbol("BTC-USD"),
        }
        assert got == {"btcusd"}, f"the same market under {len(got)} names: {sorted(got)}"

    def test_tether_gold_is_not_gold(self) -> None:
        # XAUT is an ERC-20 with its own basis and its own dated contracts.
        symbols = _mod("bybit", "symbols")
        assert symbols.feed_of_symbol("XAUTUSDT") == "xaut"
        assert symbols.feed_of_symbol("XAUTPERP") == "xaut"
        assert symbols.feed_of_symbol("XAUUSDT") == "xauusd"


class TestWhatEachVenueSubscribesTo:
    def test_hyperliquid_asks_for_the_builder_deployed_markets(self) -> None:
        # PERP_HIP3 is the only place a non-crypto market appears on that venue,
        # so omitting it would make it a coins-only duplicate of the others.
        products = [str(p) for p in _mod("hyperliquid", "settings").PRODUCTS]
        assert any("HIP3" in p.upper() for p in products), products

    def test_the_perp_venues_do_not_load_spot(self) -> None:
        # Spot has no funding, so the carry accounting would not apply to it, and
        # it would pull in thousands of instruments no rule names.
        for kind in ("bybit", "kraken", "hyperliquid"):
            products = [str(p).upper() for p in _mod(kind, "settings").PRODUCTS]
            assert not any("SPOT" in p for p in products), f"{kind} loads spot: {products}"


class TestSpotIsAProductSetting:
    """`TRADING_<VENUE>_PRODUCT=spot`; unset must leave production on the perps."""

    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch) -> None:
        for name in list(__import__("os").environ):
            if name.startswith("TRADING_"):
                monkeypatch.delenv(name, raising=False)

    def test_binance_spot_trades_the_spot_account_and_sends_no_reduce_only(
        self, monkeypatch
    ) -> None:
        """Spot's order API has no reduce-only field; the flag stays on the order, unsent."""
        from nautilus_trader.adapters.binance.common.enums import BinanceAccountType

        monkeypatch.setenv("TRADING_BINANCE_PRODUCT", "spot")
        data, execution = _mod("binance", "settings").client_configs("BINANCE")
        assert data.account_type == execution.account_type == BinanceAccountType.SPOT
        assert execution.use_reduce_only is False

    def test_binance_unset_is_still_usdt_futures(self) -> None:
        from nautilus_trader.adapters.binance.common.enums import BinanceAccountType

        data, execution = _mod("binance", "settings").client_configs("BINANCE")
        assert data.account_type == execution.account_type == BinanceAccountType.USDT_FUTURES
        assert execution.use_reduce_only is True

    def test_two_binance_accounts_stay_two_venues_with_their_own_products(
        self, monkeypatch
    ) -> None:
        """The venue-suffixed setting is per account; the kind-level one is the fallback."""
        from nautilus_trader.adapters.binance.common.enums import BinanceAccountType

        monkeypatch.setenv("TRADING_BINANCE_SPOT_PRODUCT", "spot")
        settings = _mod("binance", "settings")
        spot, perp = settings.exec_config("BINANCE_SPOT"), settings.exec_config("BINANCE")
        assert (spot.account_type, str(spot.venue)) == (BinanceAccountType.SPOT, "BINANCE_SPOT")
        assert (perp.account_type, str(perp.venue)) == (
            BinanceAccountType.USDT_FUTURES,
            "BINANCE",
        )

    def test_bybit_spot_loads_spot_and_nothing_else(self, monkeypatch) -> None:
        """Nautilus makes the account CASH only when SPOT is the sole product."""
        from nautilus_trader.adapters.bybit import BybitProductType

        monkeypatch.setenv("TRADING_BYBIT_PRODUCT", "spot")
        data, execution = _mod("bybit", "settings").client_configs("BYBIT")
        assert list(data.product_types) == list(execution.product_types) == [BybitProductType.SPOT]

    def test_bybit_unset_is_still_linear(self) -> None:
        from nautilus_trader.adapters.bybit import BybitProductType

        data, execution = _mod("bybit", "settings").client_configs("BYBIT")
        assert (
            list(data.product_types) == list(execution.product_types) == [BybitProductType.LINEAR]
        )

    @pytest.mark.parametrize(
        ("kind", "symbol"),
        [("binance", "BTCUSDT"), ("binance", "BTCUSDT-PERP"), ("bybit", "BTCUSDT-SPOT")],
    )
    def test_spot_and_perp_ids_are_one_feed(self, kind, symbol) -> None:
        """Nautilus spells the product into the symbol; the rules key on the market."""
        assert _mod(kind, "symbols").feed_of_symbol(symbol) == "btcusd"


class TestBybitSpotCanBeClosed:
    """The adapter denies every reduce-only spot order, which is every stop and close."""

    def _sent(self, monkeypatch, symbol: str) -> bool:
        import asyncio
        from types import SimpleNamespace

        from nautilus_trader.adapters.bybit.execution import BybitExecutionClient
        from nautilus_trader.model.identifiers import InstrumentId

        from till_infinity.venues.bybit.execution import SpotClosingBybitExecutionClient

        seen: list[bool] = []

        async def parent(self, command) -> None:
            seen.append(command.order.is_reduce_only)

        # Nautilus's own submit, replaced by a recorder of what it was handed.
        monkeypatch.setattr(BybitExecutionClient, "_submit_order", parent)
        order = SimpleNamespace(
            instrument_id=InstrumentId.from_str(f"{symbol}.BYBIT"), is_reduce_only=True
        )
        client = SpotClosingBybitExecutionClient.__new__(SpotClosingBybitExecutionClient)
        asyncio.run(client._submit_order(SimpleNamespace(order=order, params=None)))
        return seen[0]

    def test_a_reduce_only_spot_sell_reaches_the_venue_as_a_plain_sell(self, monkeypatch) -> None:
        assert self._sent(monkeypatch, "BTCUSDT-SPOT") is False

    def test_a_reduce_only_linear_order_is_sent_as_it_was(self, monkeypatch) -> None:
        """The control: on the perps reduce-only is supported and must still be sent."""
        assert self._sent(monkeypatch, "BTCUSDT-LINEAR") is True

    def test_the_registry_builds_this_client(self) -> None:
        from till_infinity.venues.bybit.execution import SpotClosingBybitLiveExecClientFactory

        assert registry.BY_KIND["bybit"].exec_factory() is SpotClosingBybitLiveExecClientFactory
