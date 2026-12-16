import httpx
import pytest

from omnisearch.providers.api.base import HttpProvider
from omnisearch.providers.base import ProviderError


@pytest.mark.asyncio
async def test_http_provider_retries_rate_limit_then_succeeds() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, request=request)
        return httpx.Response(200, json={"ok": True}, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = HttpProvider(client=client, retry_base_seconds=0)

    assert await provider._get_json("https://example.test/search") == {"ok": True}
    assert calls == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_http_provider_retries_via_fallback_proxy_on_network_error(monkeypatch) -> None:
    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("direct connection reset", request=request)

    fallback_kwargs: list[dict] = []

    def fallback_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"via": "sticky_proxy"}, request=request)

    original_client = httpx.AsyncClient

    def make_fallback_client(*args, **kwargs) -> httpx.AsyncClient:
        fallback_kwargs.append(kwargs)
        kwargs_without_proxy = {
            key: value for key, value in kwargs.items() if key != "proxy"
        }
        return original_client(
            *args,
            **kwargs_without_proxy,
            transport=httpx.MockTransport(fallback_handler),
        )

    monkeypatch.setattr("omnisearch.providers.api.base.httpx.AsyncClient", make_fallback_client)
    primary_client = original_client(transport=httpx.MockTransport(failing_handler))
    provider = HttpProvider(
        client=primary_client,
        max_attempts=1,
        retry_base_seconds=0,
        fallback_proxy_resolver=lambda: "http://127.0.0.1:17897",
    )

    payload = await provider._get_json("https://api.example.test/search")

    assert payload == {"via": "sticky_proxy"}
    assert len(fallback_kwargs) == 1
    assert fallback_kwargs[0]["proxy"] == "http://127.0.0.1:17897"
    assert fallback_kwargs[0]["trust_env"] is False
    assert fallback_kwargs[0]["timeout"] == 8.0
    await primary_client.aclose()


@pytest.mark.asyncio
async def test_http_provider_fast_fails_on_long_retry_after() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "30"}, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = HttpProvider(client=client, max_attempts=3, max_retry_after_seconds=3.0)

    with pytest.raises(ProviderError) as raised:
        await provider._get_json("https://example.test/search")

    assert raised.value.code == "RATE_LIMITED"
    assert calls == 1
    await client.aclose()
