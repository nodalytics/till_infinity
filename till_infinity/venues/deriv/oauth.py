from __future__ import annotations

import urllib.parse
from typing import Any

from till_infinity.venues.deriv.common.constants import DERIV_OAUTH_AUTH_URL, DERIV_OAUTH_TOKEN_URL
from till_infinity.venues.deriv.common.credentials import generate_pkce_pair

__all__ = ["build_oauth_url", "exchange_oauth_code", "generate_pkce_pair"]


def build_oauth_url(
    app_id: str,
    redirect_uri: str,
    code_challenge: str,
    *,
    scope: str = "trade read",
    auth_url: str = DERIV_OAUTH_AUTH_URL,
) -> str:
    """Return the authorization URL for the Deriv OAuth 2.0 PKCE flow."""
    params = {
        "response_type": "code",
        "client_id": app_id,
        "redirect_uri": redirect_uri,
        "scope": scope,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{auth_url}?{urllib.parse.urlencode(params)}"


async def exchange_oauth_code(
    code: str,
    code_verifier: str,
    app_id: str,
    redirect_uri: str,
    *,
    token_url: str = DERIV_OAUTH_TOKEN_URL,
) -> dict[str, Any]:
    """Exchange an OAuth authorization code for an access token."""
    import httpx

    async with httpx.AsyncClient() as http:
        resp = await http.post(
            token_url,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": app_id,
                "code_verifier": code_verifier,
            },
        )
        resp.raise_for_status()
        return resp.json()
