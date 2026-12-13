"""Deriv's wallet, payment-agent, bulk-purchase and partner calls against a real local HTTP server.

What matters most here is which calls may be retried. A retried POST can move
money twice, so only calls the venue de-duplicates retry, and every money move
carries the id that makes it so.
"""

from __future__ import annotations

from datetime import date

import orjson
import pytest
from aiohttp import web

from till_infinity.venues.deriv.common.credentials import DerivCredentials
from till_infinity.venues.deriv.common.errors import DerivHttpError
from till_infinity.venues.deriv.http.client import DerivHttpClient
from till_infinity.venues.deriv.http.partners import DerivPartners
from till_infinity.venues.deriv.http.payment_agents import DerivPaymentAgents
from till_infinity.venues.deriv.http.wallets import DerivWallets

FAIL = web.json_response(
    {"errors": [{"status": 502, "code": "BadGateway", "message": "upstream"}]}, status=502
)


class Venue:
    """Answers each `(method, path)` from a queue of responses; the last one repeats."""

    def __init__(self) -> None:
        self.seen: list[dict] = []
        self.script: dict[tuple[str, str], list] = {}

    def on(self, method: str, path: str, *responses) -> None:
        self.script[(method, path)] = list(responses)

    async def handle(self, request: web.Request) -> web.Response:
        body = await request.read()
        self.seen.append(
            {
                "method": request.method,
                "path": request.path,
                "query": dict(request.query),
                "auth": request.headers.get("Authorization"),
                "app": request.headers.get("Deriv-App-ID"),
                "json": orjson.loads(body) if body else None,
            },
        )
        queue = self.script.get((request.method, request.path)) or [web.json_response({})]
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(reply, web.Response):
            return web.Response(
                body=reply.body, status=reply.status, content_type="application/json"
            )
        if isinstance(reply, str):
            return web.Response(text=reply)
        return web.json_response(reply)


@pytest.fixture
async def venue():
    state = Venue()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", state.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    client = DerivHttpClient(
        DerivCredentials(token="tok", app_id="1089"),
        base_url=f"http://127.0.0.1:{port}",
        retry_delay_initial_ms=1,
    )
    yield state, client
    await runner.cleanup()


async def test_a_read_is_retried_after_a_gateway_error(venue) -> None:
    """The control for the two below: a GET that meets a 502 is asked again and succeeds."""
    state, client = venue
    state.on("GET", "/wallet/v1/wallets", FAIL, {"data": [{"wallet_id": "w1"}]})
    assert await DerivWallets(client).wallets() == [{"wallet_id": "w1"}]
    assert len(state.seen) == 2


async def test_a_payment_agent_transfer_is_never_retried(venue) -> None:
    """A retry would meet `RequestIDUsed` and report a transfer that went through as failed."""
    state, client = venue
    state.on("POST", "/payment-agents/v1/transfer", FAIL, {"data": {"status": "complete"}})
    with pytest.raises(DerivHttpError) as err:
        await DerivPaymentAgents(client).transfer(to_nickname="alice", amount="10", currency="USD")
    assert err.value.code == "BadGateway"
    assert len(state.seen) == 1
    assert state.seen[0]["json"]["data"]["request_id"]


async def test_a_wallet_transfer_is_retried_under_the_same_request_id(venue) -> None:
    """The venue de-duplicates on `request_id`, so the retry must reuse it, not mint one."""
    state, client = venue
    state.on("POST", "/wallet/v1/transfers", FAIL, {"data": {"request_id": "r-1"}})
    request_id = await DerivWallets(client).transfer(
        source_wallet_id="a", destination_wallet_id="b", currency="USD", amount="5.00"
    )
    first, second = state.seen
    assert first["json"]["request_id"] == second["json"]["request_id"]
    assert request_id == "r-1"
    assert first["json"]["amount"] == "5.00"


async def test_bulk_purchase_authorises_each_account_and_never_sends_the_bearer(venue) -> None:
    """Each account carries its own token; a bearer here would buy on the wrong account."""
    state, client = venue
    rows = [
        {"account_id": "A", "contract_id": 1, "buy_price": 10, "transaction_id": 7},
        {"account_id": "B", "error": {"code": "InsufficientBalance", "message": "no"}},
    ]
    state.on(
        "POST", "/trading/v1/options/contracts/bulk-purchase/demo", {"data": {"transactions": rows}}
    )
    got = await client.bulk_purchase(
        {"contract_type": "CALL"}, [("A", "pa"), ("B", "pb")], demo=True
    )
    (one,) = state.seen
    assert one["auth"] is None
    assert one["app"] == "1089"
    assert one["json"]["accounts"] == [
        {"account_id": "A", "token": "pa"},
        {"account_id": "B", "token": "pb"},
    ]
    assert got == rows


async def test_bulk_purchase_is_not_retried(venue) -> None:
    """It has no request id, so a retry would buy again on every account."""
    state, client = venue
    state.on("POST", "/trading/v1/options/contracts/bulk-purchase/real", FAIL)
    with pytest.raises(DerivHttpError):
        await client.bulk_purchase({}, [("A", "pa")], demo=False)
    assert len(state.seen) == 1


async def test_query_parameters_are_encoded_and_absent_ones_are_left_out(venue) -> None:
    state, client = venue
    state.on("GET", "/wallet/v1/transactions/main", {"data": {"transactions": []}})
    await DerivWallets(client).transactions("main", currency="USD")
    assert state.seen[0]["query"] == {"transaction_currency": "USD", "per_page": "100"}


async def test_a_cross_currency_platform_transfer_needs_its_quote_before_anything_is_sent(
    venue,
) -> None:
    state, client = venue
    with pytest.raises(ValueError, match="together"):
        await DerivWallets(client).transfer_platform(
            wallet_id="w",
            platform_name="mt5",
            platform_account_id="MTR1",
            direction="from_wallet",
            currency="USD",
            amount="1",
            wallet_currency="EUR",
        )
    assert state.seen == []


async def test_health_needs_no_token_and_answers_plain_text(venue) -> None:
    state, client = venue
    state.on("GET", "/v1/health", "OK")
    assert await client.health() == "OK"
    assert state.seen[0]["auth"] is None


async def test_partner_reports_send_iso_dates(venue) -> None:
    state, client = venue
    state.on("GET", "/applications/v1/markup-statistics", {"data": {"total_contract_count": 3}})
    got = await DerivPartners(client).markup_statistics(date(2026, 12, 1), date(2026, 12, 13))
    assert got == {"total_contract_count": 3}
    assert state.seen[0]["query"] == {"date_from": "2026-12-01", "date_to": "2026-12-13"}
