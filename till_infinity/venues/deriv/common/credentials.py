from __future__ import annotations

import base64
import hashlib
import secrets
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class DerivCredentials:
    """A bearer token for REST. `app_id` is required with a personal access token, not OAuth."""

    token: str = field(repr=False)
    app_id: str | None = None
    account_id: str | None = None

    @classmethod
    def resolve(
        cls,
        *,
        oauth_token: str | None = None,
        api_token: str | None = None,
        app_id: str | None = None,
        account_id: str | None = None,
    ) -> DerivCredentials:
        """OAuth before a personal access token. Read from config only, never the environment:
        `settings.py` resolves per-venue names, and a global fallback here would give
        a second account the first one's key."""
        token = oauth_token or api_token
        if not token:
            raise RuntimeError("No Deriv token: set oauth_token or api_token to trade")
        if not oauth_token and not app_id:
            raise RuntimeError("A Deriv personal access token also needs app_id")
        return cls(token=token, app_id=app_id, account_id=account_id)


def generate_pkce_pair() -> tuple[str, str]:
    """A PKCE `(verifier, challenge)` pair for OAuth 2.0 S256."""
    code_verifier = secrets.token_urlsafe(64)[:128]
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return code_verifier, code_challenge
