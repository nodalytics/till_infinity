"""One Bybit client serving spot and linear, which a hedged rule needs.

Nautilus allows one execution client per venue and both books are BYBIT, so the carry
needs both on one client. Spot keeps every wallet and read-back path it has alone; the
linear book is the adapter's own. A spot-only venue must be unchanged.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from nautilus_trader.core import nautilus_pyo3
from nautilus_trader.model.enums import AccountType
from nautilus_trader.model.identifiers import InstrumentId
from test_bybit_spot import _client, _held

from till_infinity.venues.bybit import settings
from till_infinity.venues.bybit.execution import SpotClosingBybitExecutionClient

SPOT, LINEAR = nautilus_pyo3.BybitProductType.SPOT, nautilus_pyo3.BybitProductType.LINEAR


@pytest.mark.parametrize(
    ("said", "want"),
    [
        ("spot,linear", (SPOT, LINEAR)),
        ("linear, spot", (SPOT, LINEAR)),
        ("spot", (SPOT,)),
        ("", (LINEAR,)),
    ],
)
def test_a_venue_takes_spot_and_linear_together_or_either_alone(monkeypatch, said, want):
    """Both words in either order are one client over both books; one word is that book;
    unset stays linear, as before."""
    monkeypatch.delenv("TRADING_BYBIT_PRODUCT", raising=False)
    if said:
        monkeypatch.setenv("TRADING_BYBIT_PRODUCT", said)
    assert settings.products("BYBIT") == want


def test_leverage_is_set_only_on_the_perps_named(monkeypatch):
    """A perp's leverage at connect; unset leaves every symbol as the account has it."""
    monkeypatch.delenv("TRADING_BYBIT_LEVERAGES", raising=False)
    assert settings.leverages("BYBIT") is None
    monkeypatch.setenv("TRADING_BYBIT_LEVERAGES", "SOLUSDT-LINEAR=1, xrpusdt-linear=2,BAD=x")
    assert settings.leverages("BYBIT") == {"SOLUSDT-LINEAR": 1, "XRPUSDT-LINEAR": 2}


def _mixed(cache, coins, linear):
    """`test_bybit_spot`'s client over both books, the adapter's linear read answered."""
    client = _client(cache, coins)
    client._product_types = [SPOT, LINEAR]
    asked = []

    async def other_positions():
        asked.append(True)
        return list(linear)

    client._other_positions = other_positions
    return client, asked


def test_a_mixed_client_reports_the_spot_wallet_and_the_adapter_s_linear():
    """The spot long comes from the wallet as on a spot-only client, and the adapter's own
    linear reports are added to it. The control, spot alone, never asks for linear."""
    cache, _ = _held("100.0")
    perp_report = SimpleNamespace(instrument_id=InstrumentId.from_str("PUMPUSDT-LINEAR.BYBIT"))
    client, asked = _mixed(cache, "100", [perp_report])
    run = SpotClosingBybitExecutionClient.generate_position_status_reports
    reports = asyncio.run(run(client, SimpleNamespace(instrument_id=None)))
    assert [str(r.instrument_id) for r in reports] == [
        "PUMPUSDT-SPOT.BYBIT",
        "PUMPUSDT-LINEAR.BYBIT",
    ]
    assert asked == [True]

    control = _client(cache, "100")
    reports = asyncio.run(run(control, SimpleNamespace(instrument_id=None)))
    assert [str(r.instrument_id) for r in reports] == ["PUMPUSDT-SPOT.BYBIT"]


def test_a_linear_instrument_is_the_adapter_s_to_report():
    """Asked about one perp, a mixed client hands the question to the adapter and never
    reads the wallet for it. The control, asked about the spot pair, reads the wallet."""
    from unittest.mock import patch

    from nautilus_trader.adapters.bybit.execution import BybitExecutionClient

    cache, _ = _held("100.0")
    client, _ = _mixed(cache, "100", [])
    called = []

    async def adapter(self, command):
        called.append(command.instrument_id)
        return []

    perp = InstrumentId.from_str("PUMPUSDT-LINEAR.BYBIT")
    run = SpotClosingBybitExecutionClient.generate_position_status_reports
    with patch.object(BybitExecutionClient, "generate_position_status_reports", adapter):
        asyncio.run(run(client, SimpleNamespace(instrument_id=perp)))
        assert called == [perp]
        assert client._http_client.asked == 0
        spot = InstrumentId.from_str("PUMPUSDT-SPOT.BYBIT")
        asyncio.run(run(client, SimpleNamespace(instrument_id=spot)))
    assert called == [perp]
    assert client._http_client.asked == 1


def test_a_bybit_spot_pair_on_a_margin_account_is_still_spot():
    """Serving linear beside it makes the account MARGIN; the spot leg must still be read
    as long only with its stop held here. The control is an FX pair on a margin account,
    which MT5 and Deriv list as a `CurrencyPair` and which may be shorted."""
    from nautilus_trader.test_kit.providers import TestInstrumentProvider
    from test_bybit_spot import PUMP

    from till_infinity.strategies import _spot

    fx = TestInstrumentProvider.default_fx_ccy("EUR/USD")
    instruments = {PUMP.id: PUMP, fx.id: fx}
    margin = SimpleNamespace(type=AccountType.MARGIN)
    strategy = SimpleNamespace(
        cache=SimpleNamespace(instrument=instruments.get),
        portfolio=SimpleNamespace(account=lambda venue: margin),
    )
    assert _spot.spot(strategy, PUMP.id)
    assert not _spot.spot(strategy, fx.id)


def test_a_carry_desk_loads_the_perp_beside_its_spot(monkeypatch):
    """The venue loads only the instruments desks name, so a carry desk on a spot symbol
    must also load its perp, or the desk stops at start. The control: no carry desk, no
    perp."""
    from till_infinity.node import desks

    monkeypatch.setenv("TRADING_STRATEGIES", "carry")
    monkeypatch.setenv("TRADING_SYMBOLS_BYBIT", "SOLUSDT-SPOT,BTCUSDT-SPOT")
    monkeypatch.setenv("TRADING_SYMBOLS_FOR_CARRY_BYBIT", "SOLUSDT-SPOT")
    monkeypatch.setenv("TRADING_VENUES", "BYBIT")
    monkeypatch.setenv("TRADING_BYBIT_PRODUCT", "spot,linear")
    perp = InstrumentId.from_str("SOLUSDT-LINEAR.BYBIT")
    assert desks.legs("BYBIT") == {perp}
    assert perp in desks.exec_client("BYBIT").instrument_provider.load_ids
    monkeypatch.setenv("TRADING_STRATEGIES", "room")
    assert desks.legs("BYBIT") == frozenset()
    assert perp not in desks.exec_client("BYBIT").instrument_provider.load_ids


def test_a_hedged_rule_is_outside_the_position_cap():
    """The carry's two legs net to no bet, so `TRADING_MAX_POSITIONS` does not count them;
    a directional rule is still counted."""
    from till_infinity.node.live import hedged

    assert "Carry" in hedged()
    assert "NfiV2" not in hedged()
    assert "Room" not in hedged()


def _short_perp(cache):
    """A short on `PUMPUSDT-LINEAR.BYBIT` in `cache`, as a carry's hedge leaves one."""
    from nautilus_trader.common.component import TestClock
    from nautilus_trader.common.factories import OrderFactory
    from nautilus_trader.model.enums import OmsType, OrderSide
    from nautilus_trader.model.identifiers import PositionId, StrategyId, TradeId, TraderId
    from nautilus_trader.model.instruments import CryptoPerpetual
    from nautilus_trader.model.objects import Price, Quantity
    from nautilus_trader.model.position import Position
    from nautilus_trader.test_kit.providers import TestInstrumentProvider
    from nautilus_trader.test_kit.stubs.events import TestEventStubs
    from test_bybit_spot import ACCOUNT

    base = CryptoPerpetual.to_dict(TestInstrumentProvider.btcusdt_perp_binance())
    perp = CryptoPerpetual.from_dict(
        {**base, "id": "PUMPUSDT-LINEAR.BYBIT", "raw_symbol": "PUMPUSDT"}
    )
    cache.add_instrument(perp)
    factory = OrderFactory(TraderId("TESTER-001"), StrategyId("Carry-PUMP"), TestClock())
    order = factory.market(perp.id, OrderSide.SELL, Quantity.from_str("2.000"))
    fill = TestEventStubs.order_filled(
        order,
        perp,
        account_id=ACCOUNT,
        position_id=PositionId("P-PERP"),
        last_px=Price.from_str("100.0"),
        trade_id=TradeId("T-PERP"),
    )
    cache.add_position(Position(perp, fill), OmsType.NETTING)
    return perp.id


class _Failing:
    """The adapter's HTTP client with the wallet answered and the linear read failing."""

    def __init__(self, wallet, fail: bool):
        self.wallet, self.fail = wallet, fail

    async def request_account_state(self, **kw):
        return await self.wallet.request_account_state(**kw)

    async def request_position_status_reports(self, **kw):
        if self.fail:
            raise RuntimeError("linear position read failed")
        return []


@pytest.mark.parametrize("fail", [True, False], ids=["read-failed", "read-empty"])
def test_a_failed_linear_read_keeps_the_held_perp(fail):
    """A failed linear read must report the cache's own short, never omit it: omitted, it reads
    as flat and reconciliation closes a carry's hedge by inference. The control, a read that
    succeeds and finds nothing, reports nothing for the perp, so the venue's flat stands."""
    from nautilus_trader.model.enums import PositionSide

    cache, _ = _held("100.0")
    perp = _short_perp(cache)
    client = _client(cache, "100")
    client._product_types = [SPOT, LINEAR]
    client._http_client = _Failing(client._http_client, fail)
    client._other_positions = lambda: SpotClosingBybitExecutionClient._other_positions(client)
    run = SpotClosingBybitExecutionClient.generate_position_status_reports
    reports = asyncio.run(run(client, SimpleNamespace(instrument_id=None)))
    perps = [r for r in reports if r.instrument_id == perp]
    if fail:
        assert [(r.position_side, str(r.quantity)) for r in perps] == [
            (PositionSide.SHORT, "2.000")
        ]
    else:
        assert perps == []
