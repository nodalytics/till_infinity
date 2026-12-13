"""Deriv wallets over REST: balances, history, exchange rates and transfers. Scope `payment`.

Amounts are decimal strings, as the API takes them. Every transfer carries a
`request_id`, which the venue de-duplicates, so it is generated when not given
and returned: resubmitting the same id is safe, and a timed-out transfer should
be resubmitted with it rather than with a new one.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any, Literal

from till_infinity.venues.deriv.http.client import DerivHttpClient

WalletType = Literal["main", "p2p", "partner", "payment_agent"]
PlatformName = Literal["mt5", "ctrader", "options", "crypto-exchange", "tradingview"]


def _amount(value: Decimal | str) -> str:
    text = str(value)
    if Decimal(text) < 0:
        raise ValueError(f"amount must not be negative, got {text}")
    return text


class DerivWallets:
    def __init__(self, http: DerivHttpClient) -> None:
        self._http = http

    async def wallets(self, *, conversion_currency: str | None = None) -> list[dict[str, Any]]:
        resp = await self._http.request(
            "GET",
            "/wallet/v1/wallets",
            query={"conversion_currency": conversion_currency},
        )
        return (resp or {}).get("data") or []

    async def transactions(
        self,
        wallet_type: WalletType,
        *,
        currency: str | None = None,
        start: int | str | None = None,
        end: int | str | None = None,
        per_page: int = 100,
        page_cursor: str | None = None,
    ) -> dict[str, Any]:
        """One page, newest first; `links.next` is the cursor for the next."""
        return (
            await self._http.request(
                "GET",
                f"/wallet/v1/transactions/{wallet_type}",
                query={
                    "transaction_currency": currency,
                    "start_date_time": start,
                    "end_date_time": end,
                    "per_page": per_page,
                    "page_cursor": page_cursor,
                },
            )
            or {}
        )

    async def exchange_rate(self, source: str, destination: str) -> dict[str, str]:
        """`exchange_rate` and the `rate_token` a cross-currency transfer must quote back."""
        resp = await self._http.request(
            "GET",
            "/wallet/v1/exchange-rate",
            query={"source_currency": source, "destination_currency": destination},
        )
        return (resp or {}).get("data") or {}

    async def transfer(
        self,
        *,
        source_wallet_id: str,
        destination_wallet_id: str,
        currency: str,
        amount: Decimal | str,
        request_id: str | None = None,
        description: str | None = None,
    ) -> str:
        """Same-currency transfer between two wallets; returns its `request_id`."""
        body = {
            "source_wallet_id": source_wallet_id,
            "destination_wallet_id": destination_wallet_id,
            "currency": currency,
            "amount": _amount(amount),
            "request_id": request_id or str(uuid.uuid4()),
        }
        return await self._post("/wallet/v1/transfers", body, description)

    async def transfer_exchange(
        self,
        *,
        source_wallet_id: str,
        source_currency: str,
        destination_wallet_id: str,
        destination_currency: str,
        amount: Decimal | str,
        quote: dict[str, str],
        request_id: str | None = None,
        description: str | None = None,
    ) -> str:
        """Cross-currency, at a `quote` from `exchange_rate`; `amount` is in the source currency."""
        body = {
            "source_wallet_id": source_wallet_id,
            "source_currency": source_currency,
            "destination_wallet_id": destination_wallet_id,
            "destination_currency": destination_currency,
            "amount": _amount(amount),
            "exchange_rate": quote["exchange_rate"],
            "rate_token": quote["rate_token"],
            "request_id": request_id or str(uuid.uuid4()),
        }
        return await self._post("/wallet/v1/transfers/exchange", body, description)

    async def transfer_platform(
        self,
        *,
        wallet_id: str,
        platform_name: PlatformName,
        platform_account_id: str,
        direction: Literal["to_wallet", "from_wallet"],
        currency: str,
        amount: Decimal | str,
        quote: dict[str, str] | None = None,
        wallet_currency: str | None = None,
        request_id: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        """Between a wallet and a real platform account. `from_wallet` funds the platform.

        A cross-currency move sends `wallet_currency` with a `quote`; the API
        refuses one without the other. A reused `request_id` is `DuplicateRequestID`.
        """
        if (quote is None) != (wallet_currency is None):
            raise ValueError("send wallet_currency and quote together, or neither")
        body: dict[str, Any] = {
            "wallet_id": wallet_id,
            "platform_name": platform_name,
            "platform_account_id": platform_account_id,
            "direction": direction,
            "currency": currency,
            "amount": _amount(amount),
            "request_id": request_id or str(uuid.uuid4()),
        }
        if quote is not None:
            body |= {
                "wallet_currency": wallet_currency,
                "exchange_rate": quote["exchange_rate"],
                "rate_token": quote["rate_token"],
            }
        if description:
            body["description"] = description
        resp = await self._http.request(
            "POST", "/wallet/v1/transfers/platforms", json=body, retry=False
        )
        return (resp or {}).get("data") or {}

    async def validate(self, **fields: Any) -> dict[str, Any]:
        """Checks a transfer without making it; an invalid one raises with the venue's reason."""
        resp = await self._http.request(
            "POST", "/wallet/v1/transfers/validate", json=fields, retry=True
        )
        return (resp or {}).get("data") or {}

    async def _post(self, path: str, body: dict[str, Any], description: str | None) -> str:
        if description:
            body["description"] = description
        # The venue de-duplicates on `request_id`, which is what makes a retry safe.
        resp = await self._http.request("POST", path, json=body, retry=True)
        return ((resp or {}).get("data") or {}).get("request_id") or body["request_id"]
