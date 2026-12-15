from __future__ import annotations

from nautilus_trader.model.instruments import Cfd, CurrencyPair

from till_infinity.venues.deriv.common.constants import DERIV_VENUE
from till_infinity.venues.deriv.parsing.instruments import parse_deriv_symbol


def test_parse_forex_is_currency_pair() -> None:
    info = {
        "symbol": "frxEURUSD",
        "display_name": "EUR/USD",
        "market": "forex",
        "pip": 0.00001,
    }
    instrument = parse_deriv_symbol(info, DERIV_VENUE)
    assert isinstance(instrument, CurrencyPair)
    assert str(instrument.base_currency) == "EUR"
    assert str(instrument.quote_currency) == "USD"
    # 0.00001 → 5 decimal places.
    assert instrument.price_precision == 5


def test_parse_crypto_is_currency_pair() -> None:
    info = {
        "symbol": "cryBTCUSD",
        "display_name": "BTC/USD",
        "market": "cryptocurrency",
        "pip": 0.01,
    }
    instrument = parse_deriv_symbol(info, DERIV_VENUE)
    assert isinstance(instrument, CurrencyPair)
    assert str(instrument.base_currency) == "BTC"
    assert str(instrument.quote_currency) == "USD"


def test_parse_synthetic_is_cfd() -> None:
    info = {
        "symbol": "R_50",
        "display_name": "Volatility 50 Index",
        "market": "synthetic_index",
        "pip": 0.0001,
    }
    instrument = parse_deriv_symbol(info, DERIV_VENUE)
    assert isinstance(instrument, Cfd)
    # No base currency: a made-up one ("V50") crashes Nautilus's Rust conversion.
    assert instrument.base_currency is None
    assert str(instrument.quote_currency) == "USD"


def test_parse_returns_none_for_empty_symbol() -> None:
    assert parse_deriv_symbol({"symbol": "", "market": "forex"}, DERIV_VENUE) is None


def test_parse_accepts_new_api_field_names() -> None:
    """
    The new Options API uses ``underlying_symbol`` / ``pip_size`` where the
    legacy API used ``symbol`` / ``pip``. The parser must accept either.
    """
    info = {
        "underlying_symbol": "R_100",
        "underlying_symbol_name": "Volatility 100 Index",
        "market": "synthetic_index",
        "pip_size": 0.01,
    }
    instrument = parse_deriv_symbol(info, DERIV_VENUE)
    assert instrument is not None
    assert str(instrument.id) == "R_100.DERIV"
