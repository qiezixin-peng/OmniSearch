from urllib.parse import urlsplit

import httpx
import pytest

from omnisearch.fetchers import FetchMode, FetchPolicyError, FetchRequest
from omnisearch.fetchers.keenable import KeenableFetcher, KeenableUnavailable
from omnisearch.security import UnsafeUrlError


@pytest.mark.asyncio
async def test_keenable_fetcher_blocks_private_url_and_wrong_mode(monkeypatch) -> None:
    async def check_url(url: str) -> None:
        if (urlsplit(url).hostname or "") == "127.0.0.1":
            raise UnsafeUrlError("private")

    monkeypatch.setattr("omnisearch.fetchers.keenable.validate_public_url", check_url)
    calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"results": []})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    fetcher = KeenableFetcher(enabled=True, client=client)
    with pytest.raises(FetchPolicyError):
        await fetcher.fetch(FetchRequest(url="https://example.com", mode=FetchMode.HTTP))
    with pytest.raises(UnsafeUrlError):
        await fetcher.fetch(
            FetchRequest(url="http://127.0.0.1:8080/secret", mode=FetchMode.KEENABLE)
        )
    assert calls == 0
    await client.aclose()


@pytest.mark.asyncio
async def test_keenable_fetcher_success_and_entry_error(monkeypatch) -> None:
    async def allow(_url: str) -> None:
        return None

    monkeypatch.setattr("omnisearch.fetchers.keenable.validate_public_url", allow)
    mode = "ok"
    seen: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, dict(request.headers)))
        if mode == "ok":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "url": "https://example.com/article",
                            "title": "Article",
                            "content": "# Hello\n\nBody text",
                            "truncated": False,
                            "total_chars": 18,
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": "https://example.com/paywall",
                        "error": {
                            "status": 422,
                            "code": "target_paywalled",
                            "message": "paywall",
                        },
                    }
                ]
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    fetcher = KeenableFetcher(enabled=True, app_title="OmniSearch-T", client=client)
    doc = await fetcher.fetch(
        FetchRequest(url="https://example.com/article", mode=FetchMode.KEENABLE)
    )
    assert doc.mode is FetchMode.KEENABLE
    assert "Body text" in doc.markdown
    assert seen[0][0] == "/v1/fetch/public"
    assert seen[0][1].get("x-keenable-title") == "OmniSearch-T"

    mode = "err"
    keyed = KeenableFetcher(enabled=True, api_key="kn-key", client=client)
    with pytest.raises(KeenableUnavailable, match="target_paywalled"):
        await keyed.fetch(
            FetchRequest(url="https://example.com/paywall", mode=FetchMode.KEENABLE)
        )
    assert seen[1][0] == "/v1/fetch"
    assert seen[1][1].get("x-api-key") == "kn-key"
    await client.aclose()


@pytest.mark.asyncio
async def test_keenable_fetcher_batch_chunking_and_pool_close(monkeypatch) -> None:
    async def check_url(url: str) -> None:
        if (urlsplit(url).hostname or "") == "127.0.0.1":
            raise UnsafeUrlError("private")

    monkeypatch.setattr("omnisearch.fetchers.keenable.validate_public_url", check_url)
    posts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        posts += 1
        if posts == 1:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"url": "https://example.com/1", "title": "1", "content": "one"},
                        {"url": "https://example.com/2-redir", "title": "2", "content": "two"},
                        {
                            "url": "https://example.com/3",
                            "error": {"status": 422, "code": "blocked", "message": "nope"},
                        },
                        {"url": "https://example.com/4", "title": "4", "content": "four"},
                        {"url": "https://example.com/5", "title": "5", "content": "five"},
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"results": [{"url": "https://example.com/6", "title": "6", "content": "six"}]},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    fetcher = KeenableFetcher(enabled=True, client=client)
    docs, errs = await fetcher.fetch_batch(
        [
            "http://127.0.0.1/secret",
            "https://example.com/1",
            "https://example.com/2",
            "https://example.com/3",
            "https://example.com/4",
            "https://example.com/5",
            "https://example.com/6",
        ]
    )
    assert posts == 2
    assert "http://127.0.0.1/secret" in errs
    assert "https://example.com/3" in errs
    assert len(docs) == 5
    assert str(docs["https://example.com/2"].final_url) == "https://example.com/2-redir"
    await client.aclose()

    owned = KeenableFetcher(enabled=True)
    pooled = owned._http_client()
    assert owned._http_client() is pooled
    await owned.aclose()
    assert owned._client is None


@pytest.mark.asyncio
async def test_keenable_fetcher_proxy_fallback(monkeypatch) -> None:
    async def allow(_url: str) -> None:
        return None

    monkeypatch.setattr("omnisearch.fetchers.keenable.validate_public_url", allow)

    def fail_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("direct failed")

    primary = httpx.AsyncClient(transport=httpx.MockTransport(fail_handler))
    captured: list[str] = []

    class FakeProxyClient:
        def __init__(self, *, proxy: str | None = None, **_kwargs):
            captured.append(proxy or "")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, _url, **_kwargs):
            return httpx.Response(
                200,
                json={"results": [{"url": "https://example.com/p", "content": "via proxy"}]},
            )

    monkeypatch.setattr("omnisearch.fetchers.keenable.httpx.AsyncClient", FakeProxyClient)
    fetcher = KeenableFetcher(
        enabled=True,
        client=primary,
        fallback_proxy_resolver=lambda: "http://127.0.0.1:17897",
    )
    doc = await fetcher.fetch(
        FetchRequest(url="https://example.com/p", mode=FetchMode.KEENABLE)
    )
    assert doc.markdown == "via proxy"
    assert captured == ["http://127.0.0.1:17897"]
    await primary.aclose()
