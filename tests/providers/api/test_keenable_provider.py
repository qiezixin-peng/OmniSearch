import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest

from omnisearch.domain.models import SearchRequest
from omnisearch.providers.api.keenable import KeenableSearchAdapter
from omnisearch.providers.base import ProviderError


@pytest.mark.asyncio
async def test_keenable_search_keyless_and_keyed() -> None:
    seen: list[tuple[str, dict[str, str], dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                request.url.path,
                dict(request.headers),
                json.loads(request.content.decode("utf-8")),
            )
        )
        return httpx.Response(
            200,
            json={
                "id": "srh_py",
                "mode": "pro",
                "results": [
                    {
                        "id": "srh_py.1",
                        "title": "Rust Lang",
                        "url": "https://www.rust-lang.org",
                        "snippet": "Fast systems language",
                        "published_at": "2026-10-01T00:00:00Z",
                    }
                ],
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = KeenableSearchAdapter(
        enabled=True,
        api_key=None,
        app_title="OmniSearch-Test",
        client=client,
    )
    req = SearchRequest(
        query_id=uuid4(),
        query="rust",
        max_results=50,
        domain="https://www.Rust-Lang.org/docs",
        date_from=datetime(2026, 1, 2, tzinfo=UTC),
        date_to=datetime(2026, 12, 30, tzinfo=UTC),
    )
    results = [item async for item in adapter.search(req)]
    assert len(results) == 1
    assert results[0].source_id == "keenable"
    assert results[0].external_identifiers["keenable_id"] == "srh_py.1"
    path, headers, body = seen[0]
    assert path == "/v1/search/public"
    assert headers.get("x-keenable-title") == "OmniSearch-Test"
    assert "x-api-key" not in headers
    assert body["max_results"] == 20
    assert body["site"] == "www.rust-lang.org"
    assert body["published_after"] == "2026-01-02"
    assert body["published_before"] == "2026-12-30"

    keyed = KeenableSearchAdapter(enabled=True, api_key="kn-secret", client=client)
    _ = [item async for item in keyed.search(SearchRequest(query_id=uuid4(), query="rust"))]
    assert seen[1][0] == "/v1/search"
    assert seen[1][1].get("x-api-key") == "kn-secret"
    assert "x-keenable-title" not in seen[1][1]
    await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "payload", "code", "retryable"),
    [
        (429, {"code": "rate_limited", "message": "slow"}, "RATE_LIMITED", True),
        (402, {"code": "insufficient_credits", "message": "empty"}, "QUOTA_EXCEEDED", False),
        (401, {"code": "invalid_key", "message": "bad"}, "AUTH_ERROR", False),
        (400, {"code": "invalid_json", "message": "bad"}, "INVALID_REQUEST", False),
        (502, {"code": "upstream", "message": "err"}, "UPSTREAM_ERROR", True),
    ],
)
async def test_keenable_search_error_classification(
    status: int, payload: dict, code: str, retryable: bool
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=payload)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = KeenableSearchAdapter(enabled=True, client=client)
    with pytest.raises(ProviderError) as exc_info:
        _ = [item async for item in adapter.search(SearchRequest(query_id=uuid4(), query="q"))]
    assert exc_info.value.code == code
    assert exc_info.value.retryable is retryable
    await client.aclose()
