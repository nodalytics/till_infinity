from __future__ import annotations

from till_infinity.venues.deriv import dispose_cached_clients, factories


def test_dispose_clears_http_client_cache() -> None:
    factories._get_http_client.cache_clear()
    factories._get_provider_for.cache_clear()
    info = factories._get_http_client.cache_info()
    assert info.currsize == 0


def test_dispose_is_idempotent() -> None:
    dispose_cached_clients()
    dispose_cached_clients()
    assert factories._get_http_client.cache_info().currsize == 0
    assert factories._get_provider_for.cache_info().currsize == 0


def test_dispose_exposed_in_public_api() -> None:
    import till_infinity.venues.deriv as pkg

    assert "dispose_cached_clients" in pkg.__all__
    assert callable(pkg.dispose_cached_clients)


def test_public_api_exports_expected_surface() -> None:
    import till_infinity.venues.deriv as pkg

    for name in [
        "DERIV",
        "DERIV_VENUE",
        "DERIV_CLIENT_ID",
        "DerivDataClientConfig",
        "DerivExecClientConfig",
        "DerivInstrumentProviderConfig",
        "DerivLiveDataClientFactory",
        "DerivLiveExecClientFactory",
        "DerivDataClient",
        "DerivExecutionClient",
        "DerivInstrumentProvider",
        "DerivHttpClient",
        "DerivWebSocketClient",
        "DerivContractCategory",
        "DerivContractType",
        "build_oauth_url",
        "exchange_oauth_code",
        "generate_pkce_pair",
    ]:
        assert hasattr(pkg, name), f"public export missing: {name}"
        assert name in pkg.__all__, f"{name} not in __all__"
