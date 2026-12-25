"""A position the engine invented to net an instrument is closed once Deriv holds nothing behind it.

Found on tis: the minute's position check ran between Deriv stopping a JD75 multiplier out
and the stop reaching the node, so the engine offset the rule's 1.059855 long with an
invented `JD75.DERIV-EXTERNAL` short at the entry's 2,999.26. The stop then closed the long
and the short stayed, flagged about 1,300 times a day and through a restart: the engine's
own closing fill reuses any filled order of the same side, size and price, and the rule's
entry was one, so every attempt was a no-op.
"""

from __future__ import annotations

import asyncio
import shutil

import pytest
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import PositionStatusReport
from nautilus_trader.model.enums import PositionSide
from nautilus_trader.model.events import PositionOpened
from nautilus_trader.model.identifiers import AccountId, PositionId

from .fake_server import FakeDeriv, until
from .test_multiplier_node import ENTRY, UNITS, _protected_buy, _ready, multipliers
from .test_node_e2e import UNDERLYING, Recorder, _drive
from .test_restart_keeps_a_position import (  # noqa: F401 - `redis` is a fixture
    _SOLD_FIELDS,
    _run,
    _Venue,
    redis,
)

INVENTED = PositionId(f"{UNDERLYING}-EXTERNAL")
_HELD = {"contract_id": 555, "underlying_symbol": "R_75", **_SOLD_FIELDS}
_SOLD = {**_HELD, "is_sold": 1, "sell_price": "4.20"}
_CHECKED = {
    "reconciliation": True,
    "position_check_interval_secs": 1.0,
    "position_check_threshold_ms": 500,
    "reconciliation_startup_delay_secs": 0.0,
}


async def _invent(node, probe) -> None:
    """What the engine did on tis: reconcile the instrument against a flat venue while the
    rule's long was open, which nets it with an opposite EXTERNAL short at its entry."""
    flat = PositionStatusReport(
        account_id=AccountId("DERIV-001"), instrument_id=UNDERLYING,
        position_side=PositionSide.FLAT, quantity=probe.instrument.make_qty(0),
        report_id=UUID4(), ts_last=0, ts_init=0,
    )  # fmt: skip
    node.kernel.exec_engine._reconcile_position_report(flat)
    await until(lambda: _invented(probe) is not None, timeout=5.0)
    assert float(_invented(probe).signed_qty) == -UNITS
    assert float(_invented(probe).avg_px_open) == ENTRY


def _invented(probe):
    position = probe.cache.position(INVENTED)
    return position if position is not None and position.is_open else None


async def _stopped_out(server: FakeDeriv) -> None:
    """Deriv's stop closes the rule's contract for $4.20 on the $5 stake."""
    server.on("portfolio", {"portfolio": {"contracts": []}})
    server.on("proposal_open_contract", {"proposal_open_contract": _SOLD})
    frame = {"msg_type": "proposal_open_contract", "subscription": {"id": "poc"}}
    await server.push({**frame, "proposal_open_contract": _SOLD})


def _checked(contract_open: bool) -> dict:
    """Open a protected buy, invent the offset, then let Deriv keep the contract or stop it
    out, and run the position check every second."""
    seen: dict = {}

    def setup(server: FakeDeriv) -> None:
        multipliers(server)
        server.on("profit_table", {"profit_table": {"transactions": []}})
        server.on("portfolio", {"portfolio": {"contracts": [_HELD]}})

    async def body(node, probe, server, issued) -> None:
        await _ready(probe)
        _protected_buy(probe, stop=19_920.0, target=20_100.0)
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        await _invent(node, probe)
        if not contract_open:
            await _stopped_out(server)
        await asyncio.sleep(4.0)
        seen["invented"] = _invented(probe)
        seen["net"] = float(probe.portfolio.net_position(UNDERLYING))
        seen["open"] = [p.id for p in probe.cache.positions_open()]
        seen["pnl"] = {p.id: float(p.realized_pnl) for p in probe.cache.positions_closed()}

    _drive(body, strategy=Recorder(buy=False), setup=setup, engine=_CHECKED)
    return seen


def test_an_invented_offset_left_after_derivs_stop_is_closed_for_no_pnl() -> None:
    """The tis case. The rule's long closes at Deriv's -$0.80; the invented short closes at
    its own open price for nothing, since nothing at Deriv ever stood behind it."""
    seen = _checked(contract_open=False)
    assert seen["invented"] is None
    assert seen["open"] == []
    assert seen["net"] == 0.0
    assert seen["pnl"][INVENTED] == 0.0
    (rule,) = [pnl for pid, pnl in seen["pnl"].items() if pid != INVENTED]
    assert rule == pytest.approx(-0.80, abs=0.01)


def test_the_rules_position_on_a_contract_deriv_still_holds_stays_open() -> None:
    """The control: the same offset while Deriv still lists the contract open. The invented
    short goes and the rule's long, which Deriv does hold, stays open."""
    seen = _checked(contract_open=True)
    assert seen["invented"] is None
    assert len(seen["open"]) == 1
    assert seen["open"][0] != INVENTED
    assert seen["net"] == UNITS
    assert seen["pnl"] == {INVENTED: 0.0}


@pytest.mark.skipif(shutil.which("redis-server") is None, reason="needs redis-server")
def test_an_invented_offset_persisted_across_a_restart_is_closed_at_start(redis) -> None:  # noqa: F811
    """On tis the offset survived a restart in the persisted cache. The restarted node,
    with Deriv holding nothing, closes it in its start-up reconciliation."""
    venue = _Venue()
    after: dict = {}
    try:

        async def before(node, probe) -> None:
            await _ready(probe)
            _protected_buy(probe, stop=19_920.0, target=20_100.0)
            await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
            await _invent(node, probe)
            await _stopped_out(venue.server)
            await until(lambda: len(probe.cache.positions_open()) == 1, timeout=5.0)

        async def restarted(node, probe) -> None:
            await _ready(probe)
            await asyncio.sleep(3.0)
            after["open"] = probe.cache.positions_open()
            after["invented"] = probe.cache.position(INVENTED)

        _run(venue, before)
        _run(venue, restarted)
    finally:
        venue.close()
    assert after["open"] == []
    assert after["invented"].is_closed
    assert float(after["invented"].realized_pnl) == 0.0
