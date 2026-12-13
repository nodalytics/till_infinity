"""
Tests for ``build_proposal_request`` — the pure, testable shape-building
helper that backs ``DerivExecutionClient._submit_order``.

Uses SimpleNamespace stand-ins for Nautilus orders. A single smoke test
exercises a real ``LimitOrder`` at the end to catch any Nautilus field
renames.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from nautilus_trader.model.enums import OrderSide

from till_infinity.venues.deriv.common.enums import DerivContractCategory
from till_infinity.venues.deriv.common.symbol import deriv_instrument_id
from till_infinity.venues.deriv.execution import build_proposal_request


def _fake_order(
    *,
    symbol: str = "R_50",
    side: OrderSide = OrderSide.BUY,
    quantity: float = 10.0,
    tags: list[str] | dict | None = None,
    trigger_price: float | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        instrument_id=deriv_instrument_id(symbol),
        side=side,
        quantity=SimpleNamespace(as_double=lambda: quantity),
        tags=tags or [],
        trigger_price=trigger_price,
    )


def test_rise_fall_body_shape() -> None:
    body = build_proposal_request(
        _fake_order(),
        category=DerivContractCategory.RISE_FALL,
        currency="USD",
        default_multiplier=100,
        default_duration=5,
        default_duration_unit="m",
    )
    assert body == {
        "proposal": 1,
        "amount": 10.0,
        "basis": "stake",
        "contract_type": "CALL",
        "currency": "USD",
        "underlying_symbol": "R_50",
        "duration": 5,
        "duration_unit": "m",
    }


def test_rise_fall_sell_picks_put() -> None:
    body = build_proposal_request(
        _fake_order(side=OrderSide.SELL),
        category=DerivContractCategory.RISE_FALL,
        currency="USD",
        default_multiplier=100,
        default_duration=5,
        default_duration_unit="m",
    )
    assert body["contract_type"] == "PUT"


def test_multiplier_adds_multiplier_and_omits_duration() -> None:
    body = build_proposal_request(
        _fake_order(),
        category=DerivContractCategory.MULTIPLIER,
        currency="USD",
        default_multiplier=200,
        default_duration=5,
        default_duration_unit="m",
    )
    assert body["contract_type"] == "MULTUP"
    assert body["multiplier"] == 200
    assert "duration" not in body
    assert "duration_unit" not in body


def test_multiplier_tags_override_multiplier_and_add_limit_order() -> None:
    order = _fake_order(
        tags=["multiplier=500", "stop_loss=50", "take_profit=120"],
    )
    body = build_proposal_request(
        order,
        category=DerivContractCategory.MULTIPLIER,
        currency="USD",
        default_multiplier=100,
        default_duration=5,
        default_duration_unit="m",
    )
    assert body["multiplier"] == 500
    assert body["limit_order"] == {"stop_loss": 50.0, "take_profit": 120.0}


def test_accumulator_growth_rate_default_and_override() -> None:
    body = build_proposal_request(
        _fake_order(),
        category=DerivContractCategory.ACCUMULATOR,
        currency="USD",
        default_multiplier=100,
        default_duration=5,
        default_duration_unit="m",
    )
    assert body["contract_type"] == "ACCU"
    assert body["growth_rate"] == pytest.approx(0.01)
    assert "duration" not in body

    body_override = build_proposal_request(
        _fake_order(tags=["growth_rate=0.05", "take_profit=30"]),
        category=DerivContractCategory.ACCUMULATOR,
        currency="USD",
        default_multiplier=100,
        default_duration=5,
        default_duration_unit="m",
    )
    assert body_override["growth_rate"] == pytest.approx(0.05)
    assert body_override["limit_order"] == {"take_profit": 30.0}


def test_touch_contract_with_barrier_from_trigger_price() -> None:
    body = build_proposal_request(
        _fake_order(trigger_price=150.25),
        category=DerivContractCategory.TOUCH,
        currency="USD",
        default_multiplier=100,
        default_duration=5,
        default_duration_unit="m",
    )
    assert body["contract_type"] == "ONETOUCH"
    assert body["barrier"] == "150.25"
    assert body["duration"] == 5


def test_tags_can_add_second_barrier() -> None:
    body = build_proposal_request(
        _fake_order(tags=["barrier=100", "barrier2=200"]),
        category=DerivContractCategory.ENDS_BETWEEN,
        currency="USD",
        default_multiplier=100,
        default_duration=5,
        default_duration_unit="m",
    )
    assert body["contract_type"] == "EXPIRYRANGE"
    assert body["barrier"] == "100"
    assert body["barrier2"] == "200"


def test_duration_override_via_tags() -> None:
    body = build_proposal_request(
        _fake_order(tags=["duration=30", "duration_unit=s"]),
        category=DerivContractCategory.RISE_FALL,
        currency="USD",
        default_multiplier=100,
        default_duration=5,
        default_duration_unit="m",
    )
    assert body["duration"] == 30
    assert body["duration_unit"] == "s"


def test_tick_contracts_carry_selected_tick_and_payout() -> None:
    body = build_proposal_request(
        _fake_order(tags=["selected_tick=3", "payout_per_point=1.5"]),
        category=DerivContractCategory.TICK_HIGH,
        currency="USD",
        default_multiplier=100,
        default_duration=5,
        default_duration_unit="m",
    )
    assert body["contract_type"] == "TICKHIGH"
    assert body["selected_tick"] == 3
    assert body["payout_per_point"] == pytest.approx(1.5)


def test_dict_tags_also_work() -> None:
    body = build_proposal_request(
        _fake_order(tags={"multiplier": 300, "stop_loss": 10.0}),
        category=DerivContractCategory.MULTIPLIER,
        currency="USD",
        default_multiplier=100,
        default_duration=5,
        default_duration_unit="m",
    )
    assert body["multiplier"] == 300
    assert body["limit_order"] == {"stop_loss": 10.0}


def test_with_real_nautilus_limit_order() -> None:
    from nautilus_trader.core.uuid import UUID4
    from nautilus_trader.model.enums import TimeInForce
    from nautilus_trader.model.identifiers import ClientOrderId, StrategyId, TraderId
    from nautilus_trader.model.objects import Price, Quantity
    from nautilus_trader.model.orders import LimitOrder

    order = LimitOrder(
        trader_id=TraderId("TEST-001"),
        strategy_id=StrategyId("S-RR-001"),
        instrument_id=deriv_instrument_id("R_100"),
        client_order_id=ClientOrderId("cid-real-1"),
        order_side=OrderSide.BUY,
        quantity=Quantity.from_int(25),
        price=Price.from_str("100.50"),
        init_id=UUID4(),
        ts_init=1_700_000_000_000_000_000,
        time_in_force=TimeInForce.GTC,
    )
    # LimitOrder doesn't declare ``tags`` in all Nautilus versions;
    # the extractor tolerates its absence.
    body = build_proposal_request(
        order,
        category=DerivContractCategory.RISE_FALL,
        currency="USD",
        default_multiplier=100,
        default_duration=5,
        default_duration_unit="m",
    )
    assert body["underlying_symbol"] == "R_100"
    assert body["contract_type"] == "CALL"
    assert body["amount"] == 25.0


def test_the_field_name_is_the_live_host_s_and_the_legacy_one_is_still_reachable():
    """**`/websockets/v3` called it `symbol`; the host that replaced it rejects
    that spelling and wants `underlying_symbol`.** Asserted both ways because
    the switch has not been validated against a live account - the adapter's own
    battery last ran in April 2026, against the host that now answers 520.
    """
    from till_infinity.venues.deriv.common.symbol import names

    assert names("R_50") == {"underlying_symbol": "R_50"}
    assert names("R_50", legacy=True) == {"symbol": "R_50"}
    # Never both, or one of them is the one the server reads.
    assert len(names("R_50")) == 1
