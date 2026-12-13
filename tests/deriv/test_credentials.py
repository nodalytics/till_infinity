from __future__ import annotations

import base64
import hashlib

import pytest

from till_infinity.venues.deriv.common.constants import (
    DERIV_API_TOKEN_ENV,
    DERIV_APP_ID_ENV,
    DERIV_OAUTH_TOKEN_ENV,
)
from till_infinity.venues.deriv.common.credentials import (
    DerivCredentials,
    generate_pkce_pair,
    load_app_id,
    load_auth_token,
)


def test_load_app_id_explicit_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DERIV_APP_ID_ENV, "env-app")
    assert load_app_id("explicit-app") == "explicit-app"


def test_load_app_id_falls_back_to_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DERIV_APP_ID_ENV, "env-app")
    assert load_app_id(None) == "env-app"


def test_load_app_id_missing_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(DERIV_APP_ID_ENV, raising=False)
    with pytest.raises(RuntimeError, match=DERIV_APP_ID_ENV):
        load_app_id(None)


def test_auth_token_oauth_beats_api_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DERIV_API_TOKEN_ENV, "api-env")
    monkeypatch.setenv(DERIV_OAUTH_TOKEN_ENV, "oauth-env")
    # Explicit OAuth wins over both env vars.
    assert (
        load_auth_token(oauth_token="oauth-explicit", api_token="api-explicit") == "oauth-explicit"
    )
    # Explicit API token still wins over env OAuth only when OAuth env is absent.
    monkeypatch.delenv(DERIV_OAUTH_TOKEN_ENV, raising=False)
    assert load_auth_token(oauth_token=None, api_token="api-explicit") == "api-explicit"


def test_auth_token_falls_back_to_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(DERIV_OAUTH_TOKEN_ENV, raising=False)
    monkeypatch.setenv(DERIV_API_TOKEN_ENV, "api-env")
    assert load_auth_token() == "api-env"


def test_auth_token_none_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(DERIV_API_TOKEN_ENV, raising=False)
    monkeypatch.delenv(DERIV_OAUTH_TOKEN_ENV, raising=False)
    assert load_auth_token() is None


def test_credentials_is_authenticated() -> None:
    assert DerivCredentials(app_id="x", auth_token="t").is_authenticated is True
    assert DerivCredentials(app_id="x", auth_token=None).is_authenticated is False


def test_generate_pkce_pair_shape() -> None:
    verifier, challenge = generate_pkce_pair()
    # S256 PKCE: 43 <= len(verifier) <= 128; challenge = BASE64URL(SHA256(verifier)), 43 chars.
    assert 43 <= len(verifier) <= 128
    assert len(challenge) == 43
    # Recompute and compare.
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    assert challenge == expected


def test_generate_pkce_pair_fresh_each_call() -> None:
    v1, _ = generate_pkce_pair()
    v2, _ = generate_pkce_pair()
    assert v1 != v2
