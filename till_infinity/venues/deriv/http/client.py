from __future__ import annotations

import asyncio
import random
from typing import Any

import msgspec
from nautilus_trader.core.nautilus_pyo3 import (
    HttpClient,
    HttpMethod,
    HttpResponse,
    HttpTimeoutError,
    Quota,
)

from till_infinity.venues.deriv.common.constants import DERIV_REST_BASE, DERIV_REST_RATE_PER_SEC
from till_infinity.venues.deriv.common.credentials import DerivCredentials
from till_infinity.venues.deriv.http.errors import (
    DerivAuthError,
    DerivHttpError,
    DerivRateLimitError,
)

_JSON_DECODER = msgspec.json.Decoder()
_JSON_ENCODER = msgspec.json.Encoder()

_METHOD_MAP: dict[str, HttpMethod] = {
    "GET": HttpMethod.GET,
    "POST": HttpMethod.POST,
    "PUT": HttpMethod.PUT,
    "PATCH": HttpMethod.PATCH,
    "DELETE": HttpMethod.DELETE,
}


class DerivHttpClient:
    """
    REST client for Deriv's ``/trading/v1/options`` endpoints, built on
    ``nautilus_trader.core.nautilus_pyo3.HttpClient`` so rate limiting and
    retry semantics share the Nautilus machinery used by the rest of the
    engine.

    REST covers account provisioning and OTP issuance — all live quoting /
    trading / market-data goes through the WebSocket client.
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
            default_quota=Quota.rate_per_second(DERIV_REST_RATE_PER_SEC),
        )
        self._timeout_secs = timeout_secs
        self._max_retries = max_retries
        self._retry_delay_initial_ms = retry_delay_initial_ms
        self._retry_delay_max_ms = retry_delay_max_ms

    @property
    def base_url(self) -> str:
        return self._base_url

    async def close(self) -> None:
        return None  # kept for interface parity with Kalshi

    def _headers(self, *, require_auth: bool) -> dict[str, str]:
        headers: dict[str, str] = {
            "Deriv-App-ID": self._credentials.app_id,
            "Accept": "application/json",
        }
        token = self._credentials.auth_token
        if token:
            headers["Authorization"] = f"Bearer {token}"
        elif require_auth:
            raise DerivAuthError(0, None, "Missing auth token for Deriv REST call", "-")
        return headers

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: Any | None = None,
        require_auth: bool = True,
    ) -> Any:
        if not path.startswith("/"):
            raise ValueError(f"path must start with '/', got {path!r}")

        method_upper = method.upper()
        http_method = _METHOD_MAP.get(method_upper)
        if http_method is None:
            raise ValueError(f"Unsupported HTTP method: {method!r}")

        url = f"{self._base_url}{path}"
        body_bytes = _JSON_ENCODER.encode(json) if json is not None else None

        attempt = 0
        while True:
            headers = self._headers(require_auth=require_auth)
            if body_bytes is not None:
                headers["Content-Type"] = "application/json"

            try:
                response: HttpResponse = await self._client.request(
                    http_method,
                    url,
                    headers,
                    body_bytes,
                    [],
                    int(self._timeout_secs),
                )
            except HttpTimeoutError as exc:
                if attempt >= self._max_retries:
                    raise DerivHttpError(0, None, f"timeout: {exc}", path) from exc
                await asyncio.sleep(self._backoff_seconds(attempt))
                attempt += 1
                continue

            try:
                return self._handle_response(response, path)
            except (DerivRateLimitError, DerivHttpError) as exc:
                if not self._should_retry(exc, attempt):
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
                    data = _JSON_DECODER.decode(body)
                    if isinstance(data, dict):
                        err = data.get("error") or {}
                        if isinstance(err, dict):
                            code = err.get("code")
                            message = err.get("message") or message
                        else:
                            message = data.get("message") or message
                except msgspec.DecodeError:
                    pass
            if response.status in (401, 403):
                raise DerivAuthError(response.status, code, message, path)
            if response.status == 429:
                raise DerivRateLimitError(response.status, code, message, path)
            raise DerivHttpError(response.status, code, message, path)

        if not body:
            return None
        try:
            return _JSON_DECODER.decode(body)
        except msgspec.DecodeError:
            # Some endpoints (notably ``/v1/health``) return plain text — fall
            # back to the decoded string instead of raising on the caller.
            return body.decode("utf-8", errors="replace")

    def _should_retry(self, exc: DerivHttpError, attempt: int) -> bool:
        if attempt >= self._max_retries:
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
        )
        data = (resp or {}).get("data", [])
        return data[0] if data else {}

    async def reset_demo_balance(self, account_id: str) -> dict[str, Any]:
        resp = await self.request(
            "POST",
            f"/trading/v1/options/accounts/{account_id}/reset-demo-balance",
        )
        return (resp or {}).get("data", {})

    async def get_otp(self, account_id: str) -> str:
        """
        Issue an OTP and return the full authenticated WebSocket URL. Pass
        the returned URL into ``DerivWebSocketClient.connect(otp_url=...)``.
        """
        resp = await self.request(
            "POST",
            f"/trading/v1/options/accounts/{account_id}/otp",
        )
        return (resp or {}).get("data", {}).get("url", "")

    async def health_check(self) -> dict[str, Any]:
        return await self.request("GET", "/v1/health", require_auth=False) or {}
