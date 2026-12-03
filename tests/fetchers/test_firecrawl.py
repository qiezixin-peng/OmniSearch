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
