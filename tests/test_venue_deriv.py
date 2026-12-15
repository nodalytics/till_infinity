"""The Deriv venue: our own adapter, and the feed names it has to agree on.

**This is the one venue whose client this repository owns.** Nautilus 1.231.0
ships no Deriv adapter, so `venues/deriv/` is 23 modules rather than a config
shim, and it is here because the desk reaches this broker through an MT5
terminal that no longer starts.

Two properties are worth a test and the rest of the adapter's behaviour is not
this file's business:

A **feed name that disagrees with the MT5 route** would make the same market
read as two instruments, so a measurement taken through the terminal could not
be matched to an order placed natively. Deriv's API spells a synthetic `R_75`
where its MT5 listing is `Volatility 75 Index`, and there is no derivation
between those - hence a table, and hence this test.

A **node must come up without credentials**, on the public endpoint, or the
venue cannot be registered at all.
"""

from __future__ import annotations

import pytest
from nautilus_trader.model.identifiers import InstrumentId

from till_infinity.venues import _registry as registry
from till_infinity.venues.deriv import settings as deriv_settings
from till_infinity.venues.deriv.common.constants import DERIV_WS_PUBLIC
from till_infinity.venues.deriv.symbols import BROKER_NAMES, feed_of_symbol
from till_infinity.venues.mt5.symbols import feed_of
from till_infinity.venues.mt5.symbols import feed_of_symbol as mt5_feed


class TestItIsReachable:
    def test_the_venue_is_registered_and_every_path_resolves(self) -> None:
        venue = registry.BY_KIND["deriv"]
        assert venue.venue == "DERIV"
        assert venue.data_factory().__name__ == "DerivLiveDataClientFactory"
        assert venue.exec_factory().__name__ == "DerivLiveExecClientFactory"
        assert callable(venue.config_builder())
        assert callable(venue.feed_of())

    def test_both_halves_build_with_no_credential(self, monkeypatch) -> None:
        # A node comes up on public data before a key exists; Deriv's new
        # endpoint needs neither a token nor an app_id to read.
        for name in list(__import__("os").environ):
            if name.startswith(("TRADING_", "DERIV_")):
                monkeypatch.delenv(name, raising=False)
        data, execution = deriv_settings.client_configs("DERIV")
        assert execution.api_token is None
        assert execution.oauth_token is None
        assert str(data.venue) == "DERIV"

    def test_two_accounts_read_two_keys(self, monkeypatch) -> None:
        # The venue's own name wins over the kind's, so a second Deriv account on
        # one node never trades with the first one's token.
        monkeypatch.setenv("TRADING_DERIV_API_TOKEN", "shared")
        monkeypatch.setenv("TRADING_DERIV2_API_TOKEN", "second")
        assert deriv_settings.exec_config("DERIV").api_token == "shared"
        assert deriv_settings.exec_config("DERIV2").api_token == "second"
        assert str(deriv_settings.exec_config("DERIV2").venue) == "DERIV2"

    def test_contracts_come_from_the_environment_and_a_bad_one_stops_the_node(
        self, monkeypatch
    ) -> None:
        """With no contracts the venue lists none and an options rule can never
        fire. A misspelt spec raises at configuration, not at the first order."""
        monkeypatch.delenv("TRADING_DERIV_CONTRACTS", raising=False)
        assert deriv_settings.data_config("DERIV").contracts == ()
        monkeypatch.setenv("TRADING_DERIV_CONTRACTS", "R_75:call:5m, R_75:ONETOUCH:5m:+1.5,")
        assert deriv_settings.data_config("DERIV").contracts == (
            "R_75:CALL:5m",
            "R_75:ONETOUCH:5m:+1.5",
            "R_75:PUT:5m",
            "R_75:NOTOUCH:5m:+1.5",
        )
        monkeypatch.setenv("TRADING_DERIV_CONTRACTS", "R_75:LBFLOATCALL:5m")
        with pytest.raises(ValueError, match="LBFLOATCALL"):
            deriv_settings.data_config("DERIV")


class TestTheNetwork:
    def test_live_is_the_default(self, monkeypatch) -> None:
        monkeypatch.delenv("TRADING_DERIV_ENV", raising=False)
        assert deriv_settings.exec_config("DERIV").demo is False

    @pytest.mark.parametrize("word", ["demo", "testnet"])
    def test_both_words_for_not_real_money_reach_demo(self, monkeypatch, word) -> None:
        # Deriv has a demo account and no testnet, so `testnet` must not fall
        # through to live - which is the direction that places real orders.
        monkeypatch.setenv("TRADING_DERIV_ENV", word)
        assert deriv_settings.exec_config("DERIV").demo is True

    @pytest.mark.parametrize("word", ["dmeo", "paper", "prod"])
    def test_an_unknown_word_refuses_to_start_rather_than_trade_real_money(
        self, monkeypatch, word
    ) -> None:
        """A typo for `demo` must not reach the real account. A node builds both
        clients through `client_configs`; the tests above are the control."""
        monkeypatch.setenv("TRADING_DERIV_ENV", word)
        with pytest.raises(ValueError, match=f"'{word}' is not one of"):
            deriv_settings.exec_config("DERIV")
        with pytest.raises(ValueError, match="refusing to guess"):
            deriv_settings.client_configs("DERIV")

    @pytest.mark.parametrize("word", [" Demo ", "LIVE"])
    def test_case_and_spaces_are_ignored(self, monkeypatch, word) -> None:
        monkeypatch.setenv("TRADING_DERIV_ENV", word)
        assert deriv_settings.exec_config("DERIV").demo is (word.strip().lower() == "demo")

    def test_the_default_endpoint_is_not_the_retired_one(self) -> None:
        # `/websockets/v3` answers HTTP 520 and cost three days once, read as an
        # outage; see the research record's `deriv-payouts.md`.
        assert deriv_settings.data_config("DERIV").base_url_ws == DERIV_WS_PUBLIC
        assert "/websockets/v3" not in DERIV_WS_PUBLIC


class TestOneMarketIsOneFeed:
    @pytest.mark.parametrize(("native", "broker"), sorted(BROKER_NAMES.items()))
    def test_every_synthetic_lands_where_the_mt5_route_lands(self, native, broker) -> None:
        # The whole point of the table: both routes to one broker agree.
        assert feed_of_symbol(native) == mt5_feed(broker)

    @pytest.mark.parametrize(
        ("native", "feed"),
        [
            ("frxEURUSD", "eurusd"),
            ("frxGBPUSD", "gbpusd"),
            ("frxXAUUSD", "xauusd"),
            ("frxXAGUSD", "xagusd"),
            ("cryBTCUSD", "btcusd"),
        ],
    )
    def test_a_real_market_only_loses_its_prefix(self, native, feed) -> None:
        # `frx` covers metals as well as FX, so the prefix says nothing about
        # the asset class and the remainder is already the corpus's name.
        assert feed_of_symbol(native) == feed

    def test_it_matches_the_identifier_route_too(self) -> None:
        # `feed_of` is what production calls; this must not be a third spelling.
        assert feed_of_symbol("R_75") == feed_of(InstrumentId.from_str("Volatility 75 Index.DERIV"))

    def test_an_unmapped_symbol_does_not_raise(self) -> None:
        # Deriv lists instruments this table does not name, and a feed name is
        # needed before anyone decides whether to trade one.
        assert feed_of_symbol("SOMETHING_NEW") == "something_new"


def test_a_node_built_from_the_environment_loads_deriv_instruments(monkeypatch) -> None:
    """Nautilus's provider default loads nothing, so a settings-built node started with
    no instrument for any desk and refused every subscription as unknown."""
    monkeypatch.delenv("TRADING_DERIV_ENV", raising=False)
    data, execution = deriv_settings.client_configs("DERIV")
    assert data.instrument_provider.load_all
    assert execution.instrument_provider.load_all


def test_each_listed_contract_brings_the_one_that_is_its_short(monkeypatch) -> None:
    """Deriv sells nothing short, so the short of a contract is owning its complement,
    and listing one quotes both. A step index can finish on its barrier, so its CALL's
    complement is PUTE, which wins that tie; R_75's is the plain PUT, since not every
    symbol lists PUTE. R_75's PUT, listed by hand, is not listed twice (the control),
    and a multiplier, whose other side is MULTDOWN by name, brings nothing."""
    monkeypatch.setenv(
        "TRADING_DERIV_CONTRACTS", "stpRNG:CALL:5m,R_75:CALL:5m,R_75:PUT:5m,R_75:MULTUP:x100"
    )
    assert deriv_settings.data_config("DERIV").contracts == (
        "stpRNG:CALL:5m",
        "R_75:CALL:5m",
        "R_75:PUT:5m",
        "R_75:MULTUP:x100",
        "stpRNG:PUTE:5m",
    )


@pytest.mark.parametrize(
    ("symbol", "market"),
    [
        ("R_75", "synthetic_index"),
        ("BOOM1000", "synthetic_index"),
        ("frxEURUSD", "forex"),
        ("cryBTCUSD", "cryptocurrency"),
        ("frxXAUUSD", "commodities"),
    ],
)
def test_every_deriv_instrument_states_what_sizing_needs(symbol, market) -> None:
    """Found on the live node: the synthetics were built with no `min_quantity`, so the
    sizer raised on every bar and `bands` could not size a trade on R_25, R_100, JD75 or
    BOOM1000. Each instrument the venue builds now states the smallest order - one size
    step - and the sizer reads it."""
    from nautilus_trader.model.identifiers import Venue

    from till_infinity.strategies._sizing import Venue as Sizable
    from till_infinity.venues.deriv.parsing.instruments import parse_deriv_symbol

    row = {"underlying_symbol": symbol, "market": market, "pip_size": 0.01}
    instrument = parse_deriv_symbol(row, Venue("DERIV"))
    sizable = Sizable.of(instrument)
    assert sizable.volume_min == float(instrument.size_increment) > 0


def test_an_instrument_that_states_no_minimum_is_still_refused() -> None:
    """The control: the sizer must not invent a minimum it was not told."""
    from till_infinity.strategies._sizing import Venue as Sizable

    class _Silent:
        price_increment = 0.01
        size_increment = 0.01
        min_quantity = None

    with pytest.raises(ValueError, match="does not state the fields sizing needs"):
        Sizable.of(_Silent())


@pytest.mark.parametrize(
    ("symbol", "market"),
    [("R_75", "synthetic_index"), ("BOOM1000", "synthetic_index"), ("stpRNG", "synthetic_index"),
     ("frxXAUUSD", "commodities"), ("frxEURUSD", "forex"), ("cryBTCUSD", "cryptocurrency")],
)  # fmt: skip
def test_every_deriv_instrument_converts_for_start_up_reconciliation(symbol, market) -> None:
    """Found on the live node: start-up reconciliation converts each instrument it adjusts
    fills for to Nautilus's Rust form, and a made-up base currency ("V75") is refused
    there, so the node crashed on 51 starts in a row. Every kind the venue builds converts."""
    from nautilus_trader.cache.transformers import transform_instrument_to_pyo3
    from nautilus_trader.model.identifiers import Venue

    from till_infinity.venues.deriv.parsing.instruments import parse_deriv_symbol

    instrument = parse_deriv_symbol(
        {"underlying_symbol": symbol, "market": market, "pip_size": 0.01}, Venue("DERIV")
    )
    assert transform_instrument_to_pyo3(instrument) is not None
