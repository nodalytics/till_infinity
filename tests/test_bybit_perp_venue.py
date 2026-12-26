"""Bybit perpetuals for the market makers: leverage is set once per perpetual before its first
order, and the account's margin mode moves only when a linear venue asks for it."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from nautilus_trader.core.nautilus_pyo3 import BybitMarginMode, BybitProductType
from nautilus_trader.model.identifiers import InstrumentId

from till_infinity.venues.bybit import settings
from till_infinity.venues.bybit.execution import SpotClosingBybitExecutionClient


def _client() -> SimpleNamespace:
    calls: list[tuple[str, int]] = []

    async def set_leverage(symbol: str, leverage: int) -> None:
        calls.append((symbol, leverage))

    return SimpleNamespace(
        id=SimpleNamespace(value="BYBIT"),
        _leveraged=set(),
        set_leverage=set_leverage,
        _log=SimpleNamespace(warning=lambda msg: None),
        calls=calls,
    )


def _send(client: SimpleNamespace, *symbols: str) -> None:
    for symbol in symbols:
        iid = InstrumentId.from_str(f"{symbol}.BYBIT")
        asyncio.run(SpotClosingBybitExecutionClient._levered(client, iid))


@pytest.mark.parametrize(("said", "expected"), [(None, 1), ("3", 3), ("zero", 1), ("0", 1)])
def test_a_perpetual_gets_its_leverage_once_before_its_first_order(said, expected, monkeypatch):
    """Two orders on one perpetual set its leverage once, at `TRADING_BYBIT_LEVERAGE` or 1;
    a spot pair on the same client - the control - is never touched, since spot has none."""
    monkeypatch.delenv("TRADING_BYBIT_LEVERAGE", raising=False)
    if said is not None:
        monkeypatch.setenv("TRADING_BYBIT_LEVERAGE", said)
    client = _client()
    _send(client, "CHIPUSDT-LINEAR", "CHIPUSDT-LINEAR", "CHIPUSDT-SPOT")
    assert client.calls == [("CHIPUSDT-LINEAR", expected)]


def test_a_refused_leverage_does_not_stop_the_order():
    """A refusal is logged and the order goes on; the symbol is not asked again."""
    client = _client()

    async def refuse(symbol: str, leverage: int) -> None:
        client.calls.append((symbol, leverage))
        raise RuntimeError("110043")

    client.set_leverage = refuse
    _send(client, "CHIPUSDT-LINEAR", "CHIPUSDT-LINEAR")
    assert client.calls == [("CHIPUSDT-LINEAR", 1)]


@pytest.mark.parametrize(
    ("product", "said", "expected"),
    [
        ("linear", "isolated", BybitMarginMode.ISOLATED_MARGIN),
        ("linear", None, None),
        ("linear", "nonsense", None),
        ("spot", "isolated", None),
    ],
)
def test_the_margin_mode_moves_only_when_a_linear_venue_asks(product, said, expected, monkeypatch):
    """The mode is account-wide, so unset leaves it alone, and a spot venue never sends it
    even when set - the account it would move is the one the spot desks trade."""
    monkeypatch.setenv("TRADING_BYBIT_PRODUCT", product)
    monkeypatch.delenv("TRADING_BYBIT_MARGIN_MODE", raising=False)
    if said is not None:
        monkeypatch.setenv("TRADING_BYBIT_MARGIN_MODE", said)
    assert settings.exec_config("BYBIT").margin_mode == expected


def _reader(product: BybitProductType) -> SimpleNamespace:
    asked: list[dict] = []
    client = SimpleNamespace(_product_types=[product], asked=asked)
    client._get = lambda path, params: asked.append(params) or {"list": []}
    for name in ("_reads_back", "_category", "_raw", "_rows"):
        setattr(client, name, getattr(SpotClosingBybitExecutionClient, name).__get__(client))
    return client


@pytest.mark.parametrize(
    ("product", "category", "symbol"),
    [
        (BybitProductType.LINEAR, "linear", "CHIPUSDT-LINEAR"),
        (BybitProductType.SPOT, "spot", "CHIPUSDT-SPOT"),
    ],
)
def test_a_linear_client_reads_its_orders_back_as_linear(product, category, symbol):
    """Nautilus 1.231 fails the `smpGroup` parse on linear as on spot: a filled perp order was
    reported rejected. So a linear client reads back too, asking Bybit's `linear` category for
    the raw symbol. Spot - the control - still asks `spot`."""
    client = _reader(product)
    assert client._reads_back()
    raw = client._raw(InstrumentId.from_str(f"{symbol}.BYBIT"))
    asyncio.run(client._rows("/v5/order/realtime", {"symbol": raw}))
    assert client.asked == [{"category": category, "limit": "50", "symbol": "CHIPUSDT"}]


def test_a_client_of_two_products_leaves_its_orders_to_the_adapter():
    """Read-back keys every row to one category, so a client of spot and linear together
    does not read back."""
    client = _reader(BybitProductType.SPOT)
    client._product_types = [BybitProductType.SPOT, BybitProductType.LINEAR]
    assert not client._reads_back()


@pytest.mark.parametrize(
    ("product", "extra"),
    [(BybitProductType.LINEAR, {"settleCoin": "USDT"}), (BybitProductType.SPOT, {})],
)
def test_reconciliation_lists_every_linear_order_by_its_settle_coin(product, extra):
    """Bybit refuses a linear order listing with neither a symbol nor a settle coin (10001),
    which left a restarted perp desk blind to its resting orders. Spot - the control - lists
    every order with neither."""
    client = _reader(product)
    client._cache = SimpleNamespace(order=lambda _: None)
    client._clock = SimpleNamespace(timestamp_ns=lambda: 0)
    client._log = SimpleNamespace(warning=lambda msg: None, error=lambda msg: None)
    command = SimpleNamespace(instrument_id=None, open_only=True)
    asyncio.run(SpotClosingBybitExecutionClient.generate_order_status_reports(client, command))
    assert client.asked == [{"category": client._category(), "limit": "50"} | extra]
