"""
Offline tests for the runtime contract-parameter probes.

Each test stubs ``ws_client.send`` with a coroutine that inspects the
outgoing request and returns a canned response — so the probe code runs
against deterministic server fixtures without any network.
"""

from __future__ import annotations

from typing import Any

import pytest

from till_infinity.venues.deriv.contract_probe import probe_notouch_params, probe_vanilla_barrier


class _FakeWs:
    """Minimal stand-in for DerivWebSocketClient.send."""

    def __init__(self, handler):
        self._handler = handler

    async def send(self, request: dict[str, Any], *, timeout: float = 0) -> dict[str, Any]:
        return self._handler(request)


# ---------------------------------------------------------------------------
# probe_notouch_params
# ---------------------------------------------------------------------------


_NOTOUCH_CONTRACTS_FOR = {
    "contracts_for": {
        "available": [
            # Tick band — must be excluded by the intraday filter.
            {
                "contract_type": "NOTOUCH",
                "barrier_category": "american",
                "min_contract_duration": "5t",
                "max_contract_duration": "10t",
                "barriers": 1,
            },
            # Intraday band — what the probe should pick.
            {
                "contract_type": "NOTOUCH",
                "barrier_category": "american",
                "min_contract_duration": "2m",
                "max_contract_duration": "1d",
                "barriers": 1,
            },
            # Daily band.
            {
                "contract_type": "NOTOUCH",
                "barrier_category": "american",
                "min_contract_duration": "1d",
                "max_contract_duration": "365d",
                "barriers": 1,
            },
            # Unrelated contract.
            {"contract_type": "CALL", "min_contract_duration": "1m"},
        ],
    },
}


def _no_return_error() -> dict[str, Any]:
    return {
        "error": {
            "code": "ContractBuyValidationError",
            "message": "This contract offers no return.",
        },
    }


@pytest.mark.asyncio
async def test_notouch_picks_intraday_band_and_first_winning_barrier() -> None:
    """
    The first 3 barrier offsets in the default sweep should be tried in order.
    Reject "+1.00", accept "+2.00" — that's the winner regardless of what
    the wider barriers would have done.
    """
    seen: list[str] = []

    def handler(req: dict[str, Any]) -> dict[str, Any]:
        if "contracts_for" in req:
            return _NOTOUCH_CONTRACTS_FOR
        if req.get("contract_type") == "NOTOUCH":
            seen.append(req["barrier"])
            if req["barrier"] == "+1.00":
                return _no_return_error()
            return {"proposal": {"id": "p-1", "ask_price": 1.0}}
        raise AssertionError(f"unexpected request: {req}")

    ws = _FakeWs(handler)
    result = await probe_notouch_params(ws, "R_10")

    assert result == {"duration": 2, "duration_unit": "m", "barrier": "+2.00"}
    # Probe should stop after the first accepted barrier — never tries +3.00 etc.
    assert seen == ["+1.00", "+2.00"]


@pytest.mark.asyncio
async def test_notouch_sweeps_narrow_first() -> None:
    """The default barrier sweep starts at +1.00 and widens — narrow-first."""
    barriers_seen: list[str] = []

    def handler(req: dict[str, Any]) -> dict[str, Any]:
        if "contracts_for" in req:
            return _NOTOUCH_CONTRACTS_FOR
        barriers_seen.append(req["barrier"])
        return _no_return_error()  # never accept

    ws = _FakeWs(handler)
    result = await probe_notouch_params(ws, "R_10")

    assert result is None
    # Verify the offsets were tried in ascending order on the chosen duration.
    offsets = [float(b) for b in barriers_seen[:7]]
    assert offsets == sorted(offsets)
    assert offsets[0] == 1.0  # first try is the narrowest


@pytest.mark.asyncio
async def test_notouch_returns_none_when_no_entry_in_contracts_for() -> None:
    def handler(req: dict[str, Any]) -> dict[str, Any]:
        if "contracts_for" in req:
            return {"contracts_for": {"available": [{"contract_type": "CALL"}]}}
        raise AssertionError("no probes should run if NOTOUCH is unavailable")

    ws = _FakeWs(handler)
    assert await probe_notouch_params(ws, "R_10") is None


@pytest.mark.asyncio
async def test_notouch_returns_none_when_contracts_for_errors() -> None:
    def handler(req: dict[str, Any]) -> dict[str, Any]:
        return {"error": {"code": "InvalidSymbol", "message": "nope"}}

    ws = _FakeWs(handler)
    assert await probe_notouch_params(ws, "BOGUS") is None


@pytest.mark.asyncio
async def test_notouch_returns_none_if_requested_band_missing() -> None:
    """
    Different bands use different protocol branches — tick contracts use
    ``duration_unit='t'`` and an integer tick count, while intraday uses
    seconds/minutes/hours. The probe must NOT silently cross-band.
    """
    ticks_only = {
        "contracts_for": {
            "available": [
                {
                    "contract_type": "NOTOUCH",
                    "barrier_category": "american",
                    "min_contract_duration": "5t",
                    "max_contract_duration": "10t",
                },
            ],
        },
    }

    sent: list[dict[str, Any]] = []

    def handler(req: dict[str, Any]) -> dict[str, Any]:
        if "contracts_for" in req:
            return ticks_only
        sent.append(req)
        return {"proposal": {"id": "p", "ask_price": 1.0}}

    ws = _FakeWs(handler)
    # Default prefer_band is "intraday" — no intraday entry → return None.
    assert await probe_notouch_params(ws, "R_10") is None
    assert sent == []  # never tried a probe proposal


@pytest.mark.asyncio
async def test_notouch_tick_band_uses_t_unit_when_requested() -> None:
    """``prefer_band='tick'`` should target the tick entry verbatim."""
    ticks_only = {
        "contracts_for": {
            "available": [
                {
                    "contract_type": "NOTOUCH",
                    "barrier_category": "american",
                    "min_contract_duration": "5t",
                    "max_contract_duration": "10t",
                },
            ],
        },
    }

    seen: list[dict[str, Any]] = []

    def handler(req: dict[str, Any]) -> dict[str, Any]:
        if "contracts_for" in req:
            return ticks_only
        seen.append({"d": req["duration"], "u": req["duration_unit"]})
        return {"proposal": {"id": "p", "ask_price": 1.0}}

    ws = _FakeWs(handler)
    result = await probe_notouch_params(ws, "R_10", prefer_band="tick")

    assert result is not None
    assert seen[0]["u"] == "t"
    assert result["duration_unit"] == "t"


@pytest.mark.asyncio
async def test_notouch_uses_caller_supplied_barriers() -> None:
    """Custom barrier_offsets override the default sweep order."""
    seen: list[str] = []

    def handler(req: dict[str, Any]) -> dict[str, Any]:
        if "contracts_for" in req:
            return _NOTOUCH_CONTRACTS_FOR
        seen.append(req["barrier"])
        if req["barrier"] == "+0.5":
            return {"proposal": {"id": "p", "ask_price": 1.0}}
        return _no_return_error()

    ws = _FakeWs(handler)
    result = await probe_notouch_params(
        ws,
        "R_10",
        barrier_offsets=("+0.1", "+0.5", "+1.0"),
    )

    assert result is not None
    assert result["barrier"] == "+0.5"
    assert seen[:2] == ["+0.1", "+0.5"]


# ---------------------------------------------------------------------------
# probe_vanilla_barrier
# ---------------------------------------------------------------------------


_VANILLA_BARRIER_ERROR = {
    "error": {
        "code": "ContractBuyValidationError",
        "details": {
            "field": "barrier",
            "barrier_choices": [
                "+6.810",
                "+3.590",
                "+0.000",
                "-3.580",
                "-6.800",
            ],
        },
        "message": "Barriers available are +6.810, +3.590, +0.000, -3.580, -6.800",
    },
}


def _vanilla_handler() -> Any:
    """Server returns the same barrier_choices regardless of probe params."""

    def handler(_req: dict[str, Any]) -> dict[str, Any]:
        return _VANILLA_BARRIER_ERROR

    return handler


@pytest.mark.asyncio
async def test_vanilla_atm_returns_zero_strike() -> None:
    ws = _FakeWs(_vanilla_handler())
    barrier = await probe_vanilla_barrier(
        ws,
        "R_10",
        contract_type="VANILLALONGCALL",
        direction="atm",
    )
    assert barrier == "+0.000"


@pytest.mark.asyncio
async def test_vanilla_atm_otm_call_picks_smallest_positive() -> None:
    ws = _FakeWs(_vanilla_handler())
    barrier = await probe_vanilla_barrier(
        ws,
        "R_10",
        contract_type="VANILLALONGCALL",
        direction="atm_otm",
    )
    assert barrier == "+3.590"


@pytest.mark.asyncio
async def test_vanilla_atm_otm_put_picks_smallest_negative() -> None:
    ws = _FakeWs(_vanilla_handler())
    barrier = await probe_vanilla_barrier(
        ws,
        "R_10",
        contract_type="VANILLALONGPUT",
        direction="atm_otm",
    )
    assert barrier == "-3.580"


@pytest.mark.asyncio
async def test_vanilla_otm_far_call_picks_max_positive() -> None:
    ws = _FakeWs(_vanilla_handler())
    barrier = await probe_vanilla_barrier(
        ws,
        "R_10",
        contract_type="VANILLALONGCALL",
        direction="otm_far",
    )
    assert barrier == "+6.810"


@pytest.mark.asyncio
async def test_vanilla_otm_far_put_picks_min_negative() -> None:
    ws = _FakeWs(_vanilla_handler())
    barrier = await probe_vanilla_barrier(
        ws,
        "R_10",
        contract_type="VANILLALONGPUT",
        direction="otm_far",
    )
    assert barrier == "-6.800"


@pytest.mark.asyncio
async def test_vanilla_returns_none_without_choices() -> None:
    """When the server doesn't surface barrier_choices, return None."""

    def handler(_req: dict[str, Any]) -> dict[str, Any]:
        return {"error": {"code": "InvalidSymbol", "message": "nope"}}

    ws = _FakeWs(handler)
    assert await probe_vanilla_barrier(ws, "BOGUS") is None


@pytest.mark.asyncio
async def test_vanilla_accepts_unexpected_success() -> None:
    """If the server unexpectedly accepts the probe barrier, accept it."""

    def handler(_req: dict[str, Any]) -> dict[str, Any]:
        return {"proposal": {"id": "p", "ask_price": 1.0}}

    ws = _FakeWs(handler)
    # The probe sends barrier="+999999" — if accepted, that's the result.
    barrier = await probe_vanilla_barrier(ws, "R_10")
    assert barrier == "+999999"


@pytest.mark.asyncio
async def test_vanilla_falls_back_when_call_has_no_otm_strike() -> None:
    """
    Pathological case: only zero + negative strikes available. ``atm_otm``
    on a CALL should fall back to a non-zero strike on either side rather
    than returning None.
    """
    error = {
        "error": {
            "code": "ContractBuyValidationError",
            "details": {
                "field": "barrier",
                "barrier_choices": ["+0.000", "-3.580", "-6.800"],
            },
            "message": "Barriers available are +0.000, -3.580, -6.800",
        },
    }

    def handler(_req: dict[str, Any]) -> dict[str, Any]:
        return error

    ws = _FakeWs(handler)
    barrier = await probe_vanilla_barrier(
        ws,
        "R_10",
        contract_type="VANILLALONGCALL",
        direction="atm_otm",
    )
    # Smallest non-zero strike on either side → -3.580.
    assert barrier == "-3.580"


@pytest.mark.asyncio
async def test_vanilla_skips_unparseable_choices() -> None:
    error = {
        "error": {
            "details": {
                "field": "barrier",
                "barrier_choices": ["nonsense", "+1.500", "also-bad"],
            },
        },
    }

    def handler(_req: dict[str, Any]) -> dict[str, Any]:
        return error

    ws = _FakeWs(handler)
    barrier = await probe_vanilla_barrier(
        ws,
        "R_10",
        contract_type="VANILLALONGCALL",
        direction="atm_otm",
    )
    assert barrier == "+1.500"
