"""A rate-limited contract lookup is asked again, not given up on.

`proposal_open_contract` shares an 80-a-minute bucket with `proposal`, `buy` and
`sell`, and that bucket is the venue's per *user* while `keyed_quotas` paces it per
connection - so several sockets can overrun it together. On 2026-12-15 that refused
26 lookups in one start-up and left 8 orders with no status report, because `send`
has no backoff where `subscribe` has had one since the seven-hour outage.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from till_infinity.venues.deriv import execution
from till_infinity.venues.deriv.execution import DerivExecutionClient

RATE_LIMIT = {"error": {"code": "RateLimit", "message": "You have reached the rate limit"}}
STATE = {"proposal_open_contract": {"contract_id": 1, "is_sold": 0}}


def _stub(replies: list[dict], said: list[str]) -> SimpleNamespace:
    async def _send(request, **kwargs):
        return replies.pop(0) if replies else {}

    return SimpleNamespace(
        _ws_client=SimpleNamespace(send=_send),
        _timeout=5.0,
        _log=SimpleNamespace(warning=said.append, error=said.append),
    )


@pytest.mark.asyncio
async def test_a_rate_limited_lookup_is_asked_again(monkeypatch) -> None:
    monkeypatch.setattr(execution, "STATE_BACKOFF_SECS", 0.0, raising=False)
    said: list[str] = []
    stub = _stub([dict(RATE_LIMIT), dict(STATE)], said)
    got = await DerivExecutionClient._contract_state(stub, 1)
    assert got is not None, "a lookup the venue would have answered on a retry returned None"
    assert got["contract_id"] == 1


@pytest.mark.asyncio
async def test_a_refusal_that_waiting_cannot_clear_is_not_retried(monkeypatch) -> None:
    """Only the rate limit clears by waiting. Asking again for a contract that is not
    this account's spends the same bucket that `buy` and `sell` need."""
    monkeypatch.setattr(execution, "STATE_BACKOFF_SECS", 0.0, raising=False)
    calls: list[dict] = []

    async def _send(request, **kwargs):
        calls.append(request)
        return {"error": {"code": "InvalidContractId", "message": "no such contract"}}

    stub = SimpleNamespace(
        _ws_client=SimpleNamespace(send=_send),
        _timeout=5.0,
        _log=SimpleNamespace(warning=lambda m: None, error=lambda m: None),
    )
    assert await DerivExecutionClient._contract_state(stub, 7) is None
    assert len(calls) == 1, f"a permanent refusal was asked {len(calls)} times"


@pytest.mark.asyncio
async def test_a_lookup_that_stays_refused_gives_up_and_says_so(monkeypatch) -> None:
    monkeypatch.setattr(execution, "STATE_BACKOFF_SECS", 0.0, raising=False)
    said: list[str] = []
    stub = _stub([dict(RATE_LIMIT) for _ in range(20)], said)
    assert await DerivExecutionClient._contract_state(stub, 3) is None
    assert said, "a lookup that never answered said nothing"
    assert any("3" in m for m in said)
