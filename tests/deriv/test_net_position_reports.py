"""Deriv reports one position per instrument, netted, the way Nautilus reads them.

Nautilus's position check keys the venue's reports by instrument and keeps the last one,
so on tis two R_100 contracts (9.0094 and 7.0311 units) read as 7.0311 against a cached
16.0405 and were flagged every minute as a discrepancy that did not exist.
"""

from __future__ import annotations

from decimal import Decimal

from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import PositionStatusReport
from nautilus_trader.model.enums import PositionSide
from nautilus_trader.model.identifiers import AccountId, InstrumentId, PositionId
from nautilus_trader.model.objects import Quantity

from till_infinity.venues.deriv.execution import net_by_instrument

R100 = InstrumentId.from_str("R_100.DERIV")
R75 = InstrumentId.from_str("R_75.DERIV")
ACCOUNT = AccountId("DERIV-001")


def _report(instrument, side, qty, contract):
    return PositionStatusReport(
        account_id=ACCOUNT, instrument_id=instrument, position_side=side,
        quantity=Quantity(qty, 6), venue_position_id=PositionId(f"DERIV-{contract}"),
        report_id=UUID4(), ts_last=1, ts_init=1,
    )  # fmt: skip


def _as_nautilus_reads(reports):
    """What `LiveExecutionEngine` keeps: the last report per (instrument, account)."""
    return {(r.instrument_id, r.account_id): r for r in reports}


def test_two_contracts_on_one_instrument_read_as_their_sum():
    """The tis case. Raw (the control) Nautilus would read 7.0311; netted it reads the
    16.0405 the node holds, so the check passes."""
    raw = [
        _report(R100, PositionSide.LONG, 9.009415, 1),
        _report(R100, PositionSide.LONG, 7.031096, 2),
    ]
    assert _as_nautilus_reads(raw)[(R100, ACCOUNT)].signed_decimal_qty == Decimal("7.031096")
    read = _as_nautilus_reads(net_by_instrument(raw))[(R100, ACCOUNT)]
    assert read.signed_decimal_qty == Decimal("16.040511")
    assert read.position_side == PositionSide.LONG


def test_a_long_and_a_short_net_and_a_lone_contract_keeps_its_own_report():
    reports = [
        _report(R100, PositionSide.LONG, 5.0, 1),
        _report(R100, PositionSide.SHORT, 7.0, 2),
        _report(R75, PositionSide.SHORT, 0.078174, 3),
    ]
    out = {r.instrument_id: r for r in net_by_instrument(reports)}
    assert out[R100].signed_decimal_qty == Decimal("-2")
    assert out[R100].position_side == PositionSide.SHORT
    assert out[R75] is reports[2]
    assert out[R75].venue_position_id == PositionId("DERIV-3")
