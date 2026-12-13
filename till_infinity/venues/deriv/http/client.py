from __future__ import annotations

import asyncio
import random
from typing import Any
from urllib.parse import urlencode

import orjson
from nautilus_trader.core.nautilus_pyo3 import (
    HttpClient,
    HttpMethod,
    HttpResponse,
    HttpTimeoutError,
    Quota,
)

from till_infinity.venues.deriv.common.constants import DERIV_REST_BASE, DERIV_REST_RATE_PER_MIN
from till_infinity.venues.deriv.common.credentials import DerivCredentials
from till_infinity.venues.deriv.common.errors import (
    DerivAuthError,
    DerivHttpError,
    DerivRateLimitError,
)

_METHOD_MAP: dict[str, HttpMethod] = {
    "GET": HttpMethod.GET,
    "POST": HttpMethod.POST,
    "PUT": HttpMethod.PUT,
    "PATCH": HttpMethod.PATCH,
    "DELETE": HttpMethod.DELETE,
}


class DerivHttpClient:
    """Deriv's REST API on Nautilus's Rust `HttpClient`, at 80 requests a minute.

    Trading and market data are on the socket; REST issues the socket's OTP,
    lists accounts, and carries the bulk-purchase, wallet, payment-agent and
    partner families (`wallets.py`, `payment_agents.py`, `partners.py`).
    """

    def __init__(
        self,
        credentials: DerivCredentials,
        *,
        base_url: str | None = None,
        timeout_secs: float = 30.0,
        max_retries: int = 3,
        retry_delay_initial_ms: int = 500,
        retry_delay_max_ms: int = 10_000,
    ) -> None:
        self._credentials = credentials
        self._base_url = (base_url or DERIV_REST_BASE).rstrip("/")

        self._client = HttpClient(
            default_quota=Quota.rate_per_minute(DERIV_REST_RATE_PER_MIN),
        )
        self._timeout_secs = timeout_secs
        self._max_retries = max_retries
        self._retry_delay_initial_ms = retry_delay_initial_ms
        self._retry_delay_max_ms = retry_delay_max_ms
        self._account_id: str | None = None

    @property
    def base_url(self) -> str:
        return self._base_url

    def _headers(self, *, bearer: bool = True) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if bearer:
            headers["Authorization"] = f"Bearer {self._credentials.token}"
        if self._credentials.app_id:
            headers["Deriv-App-ID"] = self._credentials.app_id
        return headers

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: Any | None = None,
        query: dict[str, Any] | None = None,
        bearer: bool = True,
        retry: bool | None = None,
    ) -> Any:
        """One REST call. `retry` defaults to GET only: a retried POST may act twice.

        Pass `retry=True` for a POST only where the venue de-duplicates it.
        """
        if not path.startswith("/"):
            raise ValueError(f"path must start with '/', got {path!r}")

        method_upper = method.upper()
        http_method = _METHOD_MAP.get(method_upper)
        if http_method is None:
            raise ValueError(f"Unsupported HTTP method: {method!r}")
        retries = self._max_retries if (method_upper == "GET" if retry is None else retry) else 0

        url = f"{self._base_url}{path}"
        params = {k: v for k, v in (query or {}).items() if v is not None}
        if params:
            url = f"{url}?{urlencode(params)}"
        body_bytes = orjson.dumps(json) if json is not None else None

        attempt = 0
        while True:
            headers = self._headers(bearer=bearer)
            if body_bytes is not None:
                headers["Content-Type"] = "application/json"

            try:
                response: HttpResponse = await self._client.request(
                    http_method,
                    url,
                    headers=headers,
                    body=body_bytes,
                    timeout_secs=int(self._timeout_secs),
                )
            except HttpTimeoutError as exc:
                if attempt >= retries:
                    raise DerivHttpError(0, None, f"timeout: {exc}", path) from exc
                await asyncio.sleep(self._backoff_seconds(attempt))
                attempt += 1
                continue

            try:
                return self._handle_response(response, path)
            except (DerivRateLimitError, DerivHttpError) as exc:
                if not self._should_retry(exc, attempt, retries):
                    raise
                await asyncio.sleep(self._backoff_seconds(attempt))
                attempt += 1

    @staticmethod
    def _handle_response(response: HttpResponse, path: str) -> Any:
        body = response.body or b""
        if response.status >= 400:
            code: str | None = None
            message: str = body.decode("utf-8", errors="replace")
            if body:
                try:
                    data = orjson.loads(body)
                except orjson.JSONDecodeError:
                    data = None
                if isinstance(data, dict):
                    errors = data.get("errors")
                    err = errors[0] if isinstance(errors, list) and errors else data.get("error")
                    if isinstance(err, dict):
                        code = err.get("code")
                        message = err.get("message") or message
            if response.status in (401, 403):
                raise DerivAuthError(response.status, code, message, path)
            if response.status == 429:
                raise DerivRateLimitError(response.status, code, message, path)
            raise DerivHttpError(response.status, code, message, path)

        if not body:
            return None
        try:
            return orjson.loads(body)
        except orjson.JSONDecodeError:
            # `/v1/health` answers plain text.
            return body.decode("utf-8", errors="replace")

    def _should_retry(self, exc: DerivHttpError, attempt: int, retries: int) -> bool:
        if attempt >= retries:
            return False
        if isinstance(exc, DerivRateLimitError):
            return True
        return 500 <= exc.status < 600

    def _backoff_seconds(self, attempt: int) -> float:
        base = self._retry_delay_initial_ms * (2**attempt)
        capped = min(base, self._retry_delay_max_ms)
        jitter = random.uniform(0, capped * 0.1)
        return (capped + jitter) / 1000.0

    # -- Options account endpoints -----------------------------------------

    async def list_accounts(self) -> list[dict[str, Any]]:
        resp = await self.request("GET", "/trading/v1/options/accounts")
        return (resp or {}).get("data", [])

    async def account_id(self, *, demo: bool) -> str:
        """The configured account, else the only one of the `demo` kind; never a guess."""
        if self._credentials.account_id:
            return self._credentials.account_id
        if self._account_id is None:
            kind = "demo" if demo else "real"
            accounts = await self.list_accounts()
            found = [a for a in accounts if str(a.get("account_type", "")).lower() == kind]
            if len(found) != 1:
                ids = [a.get("account_id") or a.get("id") for a in accounts]
                raise RuntimeError(
                    f"Cannot choose a Deriv {kind} account from {ids}; set account_id",
                )
            self._account_id = str(found[0].get("account_id") or found[0].get("id"))
        return self._account_id

    async def get_otp(self, account_id: str) -> str:
        """A single-use, 120-second WebSocket URL for `account_id`."""
        resp = await self.request(
            "POST", f"/trading/v1/options/accounts/{account_id}/otp", retry=True
        )
        url = ((resp or {}).get("data") or {}).get("url")
        if not url:
            raise DerivHttpError(200, None, "OTP response carried no url", "/otp")
        return url

    async def trading_url(self, *, demo: bool) -> str:
        return await self.get_otp(await self.account_id(demo=demo))

    async def create_account(
        self,
        *,
        currency: str = "USD",
        group: str = "row",
        account_type: str = "demo",
    ) -> dict[str, Any]:
        resp = await self.request(
            "POST",
            "/trading/v1/options/accounts",
            json={"currency": currency, "group": group, "account_type": account_type},
            retry=True,
        )
        data = (resp or {}).get("data", [])
        return data[0] if data else {}

    async def bulk_purchase(
        self,
        contract_parameters: dict[str, Any],
        accounts: list[tuple[str, str]],
        *,
        demo: bool,
    ) -> list[dict[str, Any]]:
        """Buy one contract on up to 100 `(account_id, personal_access_token)` pairs.

        Each account is authorised by its own token, never the bearer. There is
        no request id, so a call that times out is not retried: check each
        account's statement before buying again. Failures are per account.
        """
        if not 1 <= len(accounts) <= 100:
            raise ValueError(f"bulk purchase takes 1 to 100 accounts, not {len(accounts)}")
        resp = await self.request(
            "POST",
            f"/trading/v1/options/contracts/bulk-purchase/{'demo' if demo else 'real'}",
            json={
                "contract_parameters": contract_parameters,
                "accounts": [{"account_id": a, "token": t} for a, t in accounts],
            },
            bearer=False,
            retry=False,
        )
        return ((resp or {}).get("data") or {}).get("transactions", [])

    async def nickname(self) -> dict[str, Any]:
        """`external_reference_id` and `nickname`; needs the `account_manage` scope."""
        resp = await self.request("GET", "/account/v1/nickname")
        return (resp or {}).get("data") or {}

    async def health(self) -> str:
        return str(await self.request("GET", "/v1/health", bearer=False))

    async def reset_demo_balance(self, account_id: str) -> dict[str, Any]:
        resp = await self.request(
            "POST",
            f"/trading/v1/options/accounts/{account_id}/reset-demo-balance",
        )
        return (resp or {}).get("data", {})
