import json
from urllib.parse import urlsplit

import httpx
import pytest

from omnisearch.fetchers import (
    FetchMode,
    FetchPolicyError,
    FetchRequest,
    FirecrawlFetcher,
    FirecrawlUnavailable,
)
from omnisearch.security import UnsafeUrlError


@pytest.mark.asyncio
async def test_unconfigured_firecrawl_reports_not_configured(monkeypatch) -> None:
    async def allow(_url: str) -> None:
        return None

    monkeypatch.setattr("omnisearch.fetchers.firecrawl.validate_public_url", allow)
    fetcher = FirecrawlFetcher()
    assert fetcher.is_configured is False
    assert fetcher.target_kind is None
    assert await fetcher.healthcheck() is False

    with pytest.raises(FirecrawlUnavailable, match="not configured"):
        await fetcher.fetch(
            FetchRequest(url="https://example.com", mode=FetchMode.FIRECRAWL)
        )
    with pytest.raises(FetchPolicyError, match="only accepts firecrawl"):
        await fetcher.fetch(FetchRequest(url="https://example.com", mode=FetchMode.HTTP))


@pytest.mark.asyncio
async def test_firecrawl_local_vs_cloud_scrape_and_map(monkeypatch) -> None:
    async def check_url(url: str) -> None:
        if (urlsplit(url).hostname or "") == "127.0.0.1":
            raise UnsafeUrlError("private address")

    monkeypatch.setattr("omnisearch.fetchers.firecrawl.validate_public_url", check_url)
    seen: list[tuple[str, str | None, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True})
        payload = json.loads(request.content.decode("utf-8"))
        seen.append((str(request.url), request.headers.get("authorization"), payload))
        if str(request.url).endswith("/v2/scrape"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "markdown": "# Firecrawl Cleaned\n\nClean body text from adapter.",
                        "html": "<h1>Firecrawl Cleaned</h1>",
                        "links": ["https://example.com/docs"],
                        "metadata": {
                            "sourceURL": "https://example.com/final",
                            "statusCode": 200,
                            "title": "Example Docs",
                        },
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "success": True,
                "links": [
                    {"url": "https://example.com/pricing"},
                    "http://127.0.0.1:8080/internal",
                    "https://example.com/docs",
                ],
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    local_fetcher = FirecrawlFetcher(base_url="http://127.0.0.1:3002", client=client)
    assert local_fetcher.is_configured is True
    assert local_fetcher.target_kind == "local"
    assert await local_fetcher.healthcheck() is True

    cloud_fetcher = FirecrawlFetcher(api_key="fc-test-key", client=client)
    assert cloud_fetcher.target_kind == "cloud"
    assert cloud_fetcher.base_url == "https://api.firecrawl.dev"
    assert await cloud_fetcher.healthcheck() is True

    with pytest.raises(UnsafeUrlError):
        await cloud_fetcher.fetch(
            FetchRequest(url="http://127.0.0.1:8000/secret", mode=FetchMode.FIRECRAWL)
        )
    assert seen == []

    doc = await cloud_fetcher.fetch(
        FetchRequest(url="https://example.com/start", mode=FetchMode.FIRECRAWL)
    )
    assert doc.mode is FetchMode.FIRECRAWL
    assert str(doc.final_url) == "https://example.com/final"
    assert "Clean body text" in doc.markdown
    assert doc.metadata["firecrawl_target"] == "cloud"
    assert doc.metadata["links"] == ["https://example.com/docs"]
    assert seen[0][0] == "https://api.firecrawl.dev/v2/scrape"
    assert seen[0][1] == "Bearer fc-test-key"

    mapped = await local_fetcher.map_urls("https://example.com", search="pricing")
    assert mapped == ["https://example.com/pricing", "https://example.com/docs"]
    assert seen[1][0] == "http://127.0.0.1:3002/v2/map"
    assert seen[1][1] is None
    await client.aclose()


@pytest.mark.asyncio
async def test_firecrawl_raises_unavailable_on_http_error(monkeypatch) -> None:
    async def allow(_url: str) -> None:
        return None

    monkeypatch.setattr("omnisearch.fetchers.firecrawl.validate_public_url", allow)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json={"success": False, "error": "upstream blocked"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    fetcher = FirecrawlFetcher(api_key="fc-key", client=client)
    with pytest.raises(FirecrawlUnavailable, match="HTTP 502"):
        await fetcher.fetch(
            FetchRequest(url="https://example.com", mode=FetchMode.FIRECRAWL)
        )
    await client.aclose()


@pytest.mark.asyncio
async def test_firecrawl_self_hosted_filters_links_checks_meta_url_and_wraps_errors(
    monkeypatch,
) -> None:
    async def check_url(url: str) -> None:
        host = (urlsplit(url).hostname or "").lower()
        if host in {"127.0.0.1", "firecrawl.internal"} and ":3002" not in url:
            raise UnsafeUrlError("private address")
        if url.startswith("javascript:"):
            raise UnsafeUrlError("invalid scheme")

    monkeypatch.setattr("omnisearch.fetchers.firecrawl.validate_public_url", check_url)

    mode = "filter_links"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True})
        if mode == "unsafe_meta_url":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "markdown": "secret",
                        "metadata": {"url": "http://127.0.0.1:8000/admin"},
                    },
                },
            )
        if mode == "bad_json":
            return httpx.Response(200, content=b"not-json")
        if mode == "network_error":
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "markdown": "Clean body.",
                    "links": [
                        "https://example.com/docs",
                        "http://127.0.0.1:8000/internal",
                        "javascript:alert(1)",
                    ],
                    "metadata": {"sourceURL": "https://example.com/docs"},
                },
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    self_hosted = FirecrawlFetcher(base_url="http://firecrawl.internal:3002", client=client)
    assert self_hosted.target_kind == "self_hosted"
    assert await self_hosted.healthcheck() is True

    doc = await self_hosted.fetch(
        FetchRequest(url="https://example.com", mode=FetchMode.FIRECRAWL)
    )
    assert doc.metadata["links"] == ["https://example.com/docs"]

    mode = "unsafe_meta_url"
    with pytest.raises(UnsafeUrlError):
        await self_hosted.fetch(
            FetchRequest(url="https://example.com", mode=FetchMode.FIRECRAWL)
        )

    mode = "bad_json"
    with pytest.raises(FirecrawlUnavailable, match="invalid JSON"):
        await self_hosted.fetch(
            FetchRequest(url="https://example.com", mode=FetchMode.FIRECRAWL)
        )

    mode = "network_error"
    with pytest.raises(FirecrawlUnavailable, match="request error"):
        await self_hosted.fetch(
            FetchRequest(url="https://example.com", mode=FetchMode.FIRECRAWL)
        )
    await client.aclose()


@pytest.mark.asyncio
async def test_firecrawl_scrape_caps_extracted_links(monkeypatch) -> None:
    async def allow(_url: str) -> None:
        return None

    monkeypatch.setattr("omnisearch.fetchers.firecrawl.validate_public_url", allow)

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "markdown": "Clean",
                    "links": [f"https://example.com/p/{i}" for i in range(600)],
                    "metadata": {"sourceURL": "https://example.com"},
                },
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    fetcher = FirecrawlFetcher(api_key="fc-key", client=client)
    doc = await fetcher.fetch(FetchRequest(url="https://example.com", mode=FetchMode.FIRECRAWL))
    assert len(doc.metadata["links"]) == 500
    await client.aclose()


@pytest.mark.asyncio
async def test_firecrawl_scrape_ignores_non_list_links_payload(monkeypatch) -> None:
    async def allow(_url: str) -> None:
        return None

    monkeypatch.setattr("omnisearch.fetchers.firecrawl.validate_public_url", allow)

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "markdown": "Clean",
                    "links": "https://example.com/unexpected-string",
                    "metadata": {"sourceURL": "https://example.com"},
                },
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    fetcher = FirecrawlFetcher(api_key="fc-key", client=client)
    doc = await fetcher.fetch(FetchRequest(url="https://example.com", mode=FetchMode.FIRECRAWL))
    assert doc.metadata["links"] == []
    await client.aclose()
