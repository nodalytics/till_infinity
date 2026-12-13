"""The Deriv REST client against a real local HTTP server, with the pyo3 transport unmocked.

`HttpClient.request` takes `(method, url, params, headers, body, keys, timeout)`.
Passing them positionally one slot short sends the headers as query parameters
and the body as headers - an unauthenticated empty POST that no mock notices.
"""

from __future__ import annotations

import orjson
import pytest
from aiohttp import web

from till_infinity.venues.deriv.common.credentials import DerivCredentials
from till_infinity.venues.deriv.common.errors import DerivAuthError
from till_infinity.venues.deriv.http.client import DerivHttpClient


@pytest.fixture
async def server():
    seen: list[dict] = []

    async def otp(request: web.Request) -> web.Response:
        seen.append(
            {
                "path": request.path,
                "query": dict(request.query),
                "auth": request.headers.get("Authorization"),
                "app": request.headers.get("Deriv-App-ID"),
                "body": await request.read(),
            },
        )
        return web.json_response({"data": {"url": "wss://example/ws?otp=abc"}})

    async def denied(request: web.Request) -> web.Response:
        seen.append({"path": request.path, "body": await request.read()})
        return web.json_response(
            {"errors": [{"status": 401, "code": "InvalidToken", "message": "token expired"}]},
            status=401,
        )

    app = web.Application()
    app.router.add_post("/trading/v1/options/accounts/{account}/otp", otp)
    app.router.add_post("/trading/v1/options/accounts", denied)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}", seen
    await runner.cleanup()


async def test_otp_request_carries_auth_headers_not_query(server) -> None:
    """The token goes in `Authorization` and the app id in its header, never in the URL."""
    base, seen = server
    client = DerivHttpClient(DerivCredentials(token="tok", app_id="1089"), base_url=base)
    url = await client.get_otp("VRTC1")
    assert url == "wss://example/ws?otp=abc"
    (one,) = seen
    assert one["path"] == "/trading/v1/options/accounts/VRTC1/otp"
    assert one["auth"] == "Bearer tok"
    assert one["app"] == "1089"
    assert one["query"] == {}


async def test_json_body_is_sent_as_the_body(server) -> None:
    """A JSON body arrives as the request body; a 401 becomes `DerivAuthError` carrying
    the code and message from the documented `errors` list."""
    base, seen = server
    client = DerivHttpClient(
        DerivCredentials(token="tok", app_id="1089"),
        base_url=base,
        max_retries=0,
    )
    with pytest.raises(DerivAuthError) as err:
        await client.create_account()
    assert err.value.status == 401
    assert err.value.code == "InvalidToken"
    assert err.value.message == "token expired"
    (one,) = seen
    assert orjson.loads(one["body"]) == {"currency": "USD", "group": "row", "account_type": "demo"}
