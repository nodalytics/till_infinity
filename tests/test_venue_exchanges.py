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
