"""Venues a node reads and never trades: a data client with no execution client and no desk,
and a Bybit data client reading a product its execution client does not trade."""

from __future__ import annotations


def _settings(monkeypatch, **env):
    for key in ("TRADING_DATA_VENUES", "TRADING_BYBIT_DATA_PRODUCTS"):
        monkeypatch.delenv(key, raising=False)
    base = {
        "TRADING_VENUES": "BYBIT",
        "TRADING_BYBIT_PRODUCT": "linear",
        "TRADING_STRATEGIES": "orderbook_imbalance",
        "TRADING_SYMBOLS_BYBIT": "BTCUSDT-LINEAR",
        "TRADING_VENUE_KIND_BINANCE_PERP": "binance",
        "TRADING_BINANCE_PERP_PRODUCT": "futures",
        "TRADING_BINANCE_PRODUCT": "spot",
        "TRADING_SYMBOLS_BINANCE": "BTCUSDT",
        "TRADING_SYMBOLS_BINANCE_PERP": "BTCUSDT-PERP",
    }
    for key, value in {**base, **env}.items():
        monkeypatch.setenv(key, value)
    from till_infinity.node import live

    return live.settings()


def test_a_data_venue_gets_a_feed_and_no_execution_client(monkeypatch):
    """Binance spot and USDT-M futures read beside a Bybit perp node: two data clients, no
    order path to either. A venue that is also traded stays one pair. Control: unset, the
    node carries only what it trades."""
    s = _settings(monkeypatch, TRADING_DATA_VENUES="BINANCE,BINANCE_PERP,BYBIT")
    assert sorted(s.data_clients) == ["BINANCE", "BINANCE_PERP", "BYBIT"]
    assert sorted(s.exec_clients) == ["BYBIT"]
    perp = s.data_clients["BINANCE_PERP"]
    assert perp.venue.value == "BINANCE_PERP"
    assert perp.account_type.name == "USDT_FUTURES"
    assert {str(i) for i in perp.instrument_provider.load_ids} == {"BTCUSDT-PERP.BINANCE_PERP"}

    plain = _settings(monkeypatch)
    assert sorted(plain.data_clients) == ["BYBIT"]


def test_a_bybit_data_client_can_read_the_product_it_does_not_trade(monkeypatch):
    """Spot trades on spot alone, so the account stays CASH, while the feed also reads the
    linear book. Control: unset, the feed reads what the account trades."""
    from till_infinity.venues.bybit import settings

    monkeypatch.setenv("TRADING_BYBIT_PRODUCT", "spot")
    monkeypatch.setenv("TRADING_BYBIT_DATA_PRODUCTS", "spot,linear")
    assert [p.value for p in settings.data_config("BYBIT").product_types] == ["spot", "linear"]
    assert [p.value for p in settings.exec_config("BYBIT").product_types] == ["spot"]
    monkeypatch.delenv("TRADING_BYBIT_DATA_PRODUCTS")
    assert [p.value for p in settings.data_config("BYBIT").product_types] == ["spot"]
