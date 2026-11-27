import socket

import httpx
import pytest

from omnisearch.security.url_validation import (
    UnsafeUrlError,
    clear_doh_cache,
    doh_cache_stats,
    validate_public_url,
)


@pytest.fixture(autouse=True)
def _reset_doh_cache() -> None:
    clear_doh_cache()


@pytest.mark.asyncio
async def test_rejects_literal_private_ip() -> None:
    with pytest.raises(UnsafeUrlError):
        await validate_public_url("http://127.0.0.1/admin")


@pytest.mark.asyncio
async def test_rejects_malformed_port_as_unsafe_url() -> None:
    with pytest.raises(UnsafeUrlError):
        await validate_public_url("https://example.com:notaport/article")


@pytest.mark.asyncio
async def test_verifies_proxy_fake_ip_with_public_doh(monkeypatch) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.5", 443))],
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"Answer": [{"name": "example.com", "type": 1, "data": "93.184.216.34"}]},
        )

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "omnisearch.security.url_validation.httpx.AsyncClient",
        lambda *args, **kwargs: original(transport=httpx.MockTransport(handler)),
    )

    await validate_public_url("https://example.com/article")


@pytest.mark.asyncio
async def test_falls_back_to_second_doh_resolver(monkeypatch) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.8", 443))
        ],
    )
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "dns.alidns.com":
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={"Answer": [{"name": "example.com", "type": 1, "data": "93.184.216.34"}]},
        )

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "omnisearch.security.url_validation.httpx.AsyncClient",
        lambda *args, **kwargs: original(transport=httpx.MockTransport(handler)),
    )

    await validate_public_url("https://example.com/article")

    assert calls == ["dns.alidns.com", "doh.pub"]


@pytest.mark.asyncio
async def test_caches_doh_answers_for_repeated_fake_ip_lookups(monkeypatch) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.9", 443))
        ],
    )
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={"Answer": [{"name": "cached.example", "type": 1, "data": "93.184.216.34"}]},
        )

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "omnisearch.security.url_validation.httpx.AsyncClient",
        lambda *args, **kwargs: original(transport=httpx.MockTransport(handler)),
    )

    await validate_public_url("https://cached.example/one")
    await validate_public_url("https://cached.example/two")

    assert calls == 1
    stats = doh_cache_stats()
    assert stats["entries"] == 1
    assert stats["misses"] == 1
    assert stats["hits"] == 1
    clear_doh_cache()
    assert doh_cache_stats()["entries"] == 0
    assert doh_cache_stats()["hits"] == 0
