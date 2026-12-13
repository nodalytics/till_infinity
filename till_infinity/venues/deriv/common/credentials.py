from __future__ import annotations

import base64
import hashlib
import os
import secrets
from dataclasses import dataclass

from till_infinity.venues.deriv.common.constants import (
    DERIV_API_TOKEN_ENV,
    DERIV_APP_ID_ENV,
    DERIV_OAUTH_TOKEN_ENV,
)


def load_app_id(app_id: str | None = None) -> str:
    if app_id:
        return app_id
    env = os.getenv(DERIV_APP_ID_ENV)
    if not env:
        raise RuntimeError(f"No Deriv app_id configured. Set ${DERIV_APP_ID_ENV}.")
    return env


def load_auth_token(
    oauth_token: str | None = None,
    api_token: str | None = None,
) -> str | None:
    """
    Resolve the Deriv auth token. OAuth takes precedence over the legacy API
    token, and explicit args take precedence over environment variables.

    Returns ``None`` when neither is configured — public-data-only clients
    may still operate without auth.
    """
    return (
        oauth_token
        or os.getenv(DERIV_OAUTH_TOKEN_ENV)
        or api_token
        or os.getenv(DERIV_API_TOKEN_ENV)
    )


@dataclass(frozen=True, slots=True)
class DerivCredentials:
    app_id: str
    auth_token: str | None  # None = public data only

    @property
    def is_authenticated(self) -> bool:
        return self.auth_token is not None


def generate_pkce_pair() -> tuple[str, str]:
    """
    Generate a PKCE ``(verifier, challenge)`` pair for OAuth 2.0 S256.
    Verifier is 43-128 chars; challenge is BASE64URL(SHA256(verifier)).
    """
    code_verifier = secrets.token_urlsafe(64)[:128]
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return code_verifier, code_challenge
