from uuid import uuid4

import httpx
import pytest

from omnisearch.domain.enums import SourceCategory
from omnisearch.domain.models import SearchRequest
from omnisearch.providers.aliases import normalize_source_id, normalize_source_ids
from omnisearch.providers.api.documentation import MdnDocsAdapter, WikipediaAdapter


def _request(query: str, language: str = "en") -> SearchRequest:
    return SearchRequest(
        query_id=uuid4(),
        query=query,
        language=language,
        max_results=5,
    )


def test_source_aliases_normalize_common_names_and_preserve_generic_unknowns() -> None:
    assert normalize_source_id("Google_Browser") == "google"
    assert normalize_source_id("ddgs") == "duckduckgo"
    assert normalize_source_id("GH") == "github"
    assert normalize_source_id("wiki") == "wikipedia"
    assert normalize_source_id("browser") == "browser"
    assert normalize_source_ids(
        ["google_browser", "google", "ddg", "ddgs", "mdn-docs"]
    ) == ["google", "duckduckgo", "mdn"]


@pytest.mark.asyncio
async def test_wikipedia_adapter_routes_language_and_strips_html_snippets() -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "query": {
                    "search": [
                        {
                            "title": "Asyncio (Python)",
                            "pageid": 12345,
                            "snippet": (
                                'Core <span class="searchmatch">asyncio</span> '
                                "library &amp; coroutines."
                            ),
                            "timestamp": "2026-11-17T02:58:07Z",
                        }
                    ]
                }
            },
            request=request,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = WikipediaAdapter(client=client)

    results = [item async for item in adapter.search(_request("python asyncio", language="zh-CN"))]

    assert len(results) == 1
    assert seen_urls[0].startswith("https://zh.wikipedia.org/w/api.php")
    assert results[0].source_id == "wikipedia"
    assert adapter.capabilities.category is SourceCategory.DOCUMENTATION
    assert str(results[0].url) == "https://zh.wikipedia.org/wiki/Asyncio_(Python)"
    assert results[0].snippet == "Core asyncio library & coroutines."
    assert results[0].external_identifiers == {"wikipedia_page_id": "12345"}
    await client.aclose()


@pytest.mark.asyncio
async def test_mdn_docs_adapter_normalizes_locale_and_urls() -> None:
    seen_params: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "documents": [
                    {
                        "mdn_url": "/zh-CN/docs/Web/API/Fetch_API",
                        "title": "Fetch API",
                        "locale": "zh-cn",
                        "slug": "web/api/fetch_api",
                        "summary": "Fetch API provides an interface for fetching resources.",
                        "score": 42.5,
                    }
                ]
            },
            request=request,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = MdnDocsAdapter(client=client)

    results = [item async for item in adapter.search(_request("fetch api", language="zh-CN"))]

    assert len(results) == 1
    assert seen_params[0]["locale"] == "zh-CN"
    assert adapter.capabilities.category is SourceCategory.DOCUMENTATION
    assert str(results[0].url) == "https://developer.mozilla.org/zh-CN/docs/Web/API/Fetch_API"
    assert results[0].snippet == "Fetch API provides an interface for fetching resources."
    assert results[0].external_identifiers == {"mdn_slug": "web/api/fetch_api"}
    await client.aclose()
