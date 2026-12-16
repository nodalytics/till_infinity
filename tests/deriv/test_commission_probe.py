"""The data client prices one multiplier per quoted underlying, so the cost state has
Deriv's commission rate before any order is sent (`risk.volstate.decision`)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from nautilus_trader.cache.cache import Cache
from nautilus_trader.model.identifiers import InstrumentId

from till_infinity.utils import commission
from till_infinity.venues.deriv.data import DerivDataClient

R75 = InstrumentId.from_str("R_75.DERIV")
RATE = 0.00045  # R_75's, measured (venues/deriv/README.md)


def _client(listed: list[int], refused: bool = False):
    sent: list[dict] = []

    async def send(request: dict, **_) -> dict:
        sent.append(request)
        if "contracts_for" in request:
            rows = [{"contract_type": "MULTUP", "multiplier_range": listed}] if listed else []
            return {"contracts_for": {"available": rows}}
        if refused:
            return {"error": {"code": "ContractBuyValidationError", "message": "no"}}
        paid = round(RATE * request["amount"] * request["multiplier"], 2)
        return {"proposal": {"id": "P", "commission": paid}}

    return SimpleNamespace(
        _ws_client=SimpleNamespace(send=send),
        _config=SimpleNamespace(proposal_stake=10.0, currency="USD"),
        _cache=Cache(),
        _commission_probes={},
        _log=SimpleNamespace(warning=lambda msg: None),
        sent=sent,
    )


def test_the_commission_is_priced_at_the_largest_listed_multiplier_and_cached_as_a_rate():
    """$10 at x500 is $5,000 of R_75 and a $2.25 commission: the cent Deriv rounds to is
    0.2% of it, where x50's $0.23 would read the rate 2% off."""
    client = _client([50, 100, 500, 200])
    asyncio.run(DerivDataClient._learn_commission(client, R75))
    (asked,) = [r for r in client.sent if "proposal" in r]
    assert (asked["contract_type"], asked["amount"], asked["multiplier"]) == ("MULTUP", 10.0, 500)
    assert asked["underlying_symbol"] == "R_75"
    assert commission.rate(client._cache, R75) == pytest.approx(RATE)


@pytest.mark.parametrize(("listed", "refused"), [([], False), ([100], True)])
def test_no_multiplier_or_a_refused_proposal_leaves_the_rate_absent(listed, refused):
    """Absent, never guessed: a rule capping cost on this symbol stays refused."""
    client = _client(listed, refused)
    asyncio.run(DerivDataClient._learn_commission(client, R75))
    assert commission.rate(client._cache, R75) is None
    assert any("proposal" in r for r in client.sent) == bool(listed)
