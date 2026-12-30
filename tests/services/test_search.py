import asyncio
from collections.abc import AsyncIterator
from time import monotonic

import pytest

from omnisearch.domain.enums import Channel, SourceCategory
from omnisearch.domain.models import ProviderCapabilities, SearchRequest, SearchResult
from omnisearch.providers.base import ProviderAdapter, ProviderError
from omnisearch.services.search import (
    MultiSourceSearchService,
    QuickSearchCommand,
    extract_site_hosts,
    rewrite_query_for_native_source,
    select_default_sources,
)


class FakeAdapter(ProviderAdapter):
    def __init__(self, source_id: str, results=None, error: ProviderError | None = None):
        self.source_id = source_id
        self.results = results or []
        self.error = error

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            source_id=self.source_id,
            adapter_id=f"{self.source_id}_api",
            category=SourceCategory.ACADEMIC,
            channel=Channel.API,
        )

    async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
        if self.error:
            raise self.error
        for result in self.results:
            yield result


class FakeBrowserAdapter(FakeAdapter):
    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            source_id=self.source_id,
            adapter_id=f"{self.source_id}_browser",
            category=SourceCategory.WEB,
            channel=Channel.BROWSER,
        )


def paper(source: str, url: str) -> SearchResult:
    return SearchResult(
        source_id=source,
        adapter_id=f"{source}_api",
        channel=Channel.API,
        result_type="paper",
        title="Same paper",
        url=url,
        external_identifiers={"doi": "10.1000/same"},
    )


def test_arxiv_versions_share_a_canonical_entity() -> None:
    result = paper("arxiv", "https://arxiv.org/abs/1706.03762v7")
    result.external_identifiers = {"arxiv": "1706.03762v7"}
    assert MultiSourceSearchService._canonical_key(result) == "arxiv:1706.03762"


def test_arxiv_browser_pdf_url_merges_with_api_entity() -> None:
    result = paper("google", "https://arxiv.org/pdf/1706.03762v7.pdf")
    result.external_identifiers = {}
    assert MultiSourceSearchService._canonical_key(result) == "arxiv:1706.03762"


def test_bearer_token_marks_credentialed_source_configured() -> None:
    class BearerAdapter(FakeAdapter):
        bearer_token = "configured"

        @property
        def capabilities(self) -> ProviderCapabilities:
            return ProviderCapabilities(
                source_id="x",
                adapter_id="x_api",
                category=SourceCategory.COMMUNITY,
                channel=Channel.API,
                requires_credentials=True,
            )

    service = MultiSourceSearchService([BearerAdapter("x")])

    assert service.configured_sources == {"x"}


@pytest.mark.asyncio
async def test_parallel_search_merges_cross_source_doi_and_isolates_failure() -> None:
    service = MultiSourceSearchService(
        [
            FakeAdapter("crossref", [paper("crossref", "https://doi.org/10.1000/same")]),
            FakeAdapter("openalex", [paper("openalex", "https://openalex.org/W1")]),
            FakeAdapter("arxiv", error=ProviderError("RATE_LIMITED", "slow down", retryable=True)),
        ]
    )
    response = await service.search(
        QuickSearchCommand(query="paper", sources=["crossref", "openalex", "arxiv"])
    )
    assert len(response.results) == 1
    assert len(response.results[0].occurrences) == 2
    assert response.failures[0].code == "RATE_LIMITED"
    assert response.failures[0].retryable is True

    second = await service.search(QuickSearchCommand(query="paper again", sources=["arxiv"]))
    assert second.failures[0].code == "CIRCUIT_OPEN"


@pytest.mark.asyncio
async def test_identical_searches_use_ttl_cache() -> None:
    adapter = FakeAdapter("crossref", [paper("crossref", "https://doi.org/10.1000/same")])
    calls = 0
    original_search = adapter.search

    async def counted(request: SearchRequest) -> AsyncIterator[SearchResult]:
        nonlocal calls
        calls += 1
        async for result in original_search(request):
            yield result

    adapter.search = counted  # type: ignore[method-assign]
    service = MultiSourceSearchService([adapter], cache_ttl_seconds=60)
    command = QuickSearchCommand(query="same query", sources=["crossref"])

    first = await service.search(command)
    second = await service.search(command)

    assert calls == 1
    assert first.results == second.results


@pytest.mark.asyncio
async def test_concurrent_identical_searches_are_coalesced() -> None:
    class SlowAdapter(FakeAdapter):
        calls = 0

        async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
            self.calls += 1
            await asyncio.sleep(0.02)
            yield paper(self.source_id, "https://doi.org/10.1000/same")

    adapter = SlowAdapter("crossref")
    service = MultiSourceSearchService([adapter], cache_ttl_seconds=60)
    command = QuickSearchCommand(query="same query", sources=["crossref"])

    first, second = await asyncio.gather(service.search(command), service.search(command))

    assert adapter.calls == 1
    assert first.results == second.results


@pytest.mark.asyncio
async def test_provider_interval_is_measured_after_previous_completion() -> None:
    completed_at: list[float] = []
    started_at: list[float] = []

    class PacedAdapter(FakeAdapter):
        min_interval_seconds = 0.03

        async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
            started_at.append(asyncio.get_running_loop().time())
            await asyncio.sleep(0.02)
            completed_at.append(asyncio.get_running_loop().time())
            yield paper(self.source_id, f"https://example.org/{len(started_at)}")

    service = MultiSourceSearchService([PacedAdapter("crossref")])
    await asyncio.gather(
        service.search(QuickSearchCommand(query="first", sources=["crossref"])),
        service.search(QuickSearchCommand(query="second", sources=["crossref"])),
    )

    assert len(started_at) == 2
    assert started_at[1] - completed_at[0] >= 0.025


@pytest.mark.asyncio
async def test_slow_source_is_bounded_by_channel_timeout() -> None:
    class SlowAdapter(FakeAdapter):
        async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
            await asyncio.sleep(0.1)
            yield paper(self.source_id, "https://doi.org/10.1000/same")

    service = MultiSourceSearchService([SlowAdapter("crossref")], api_timeout_seconds=0.01)

    response = await service.search(QuickSearchCommand(query="slow query", sources=["crossref"]))

    assert response.results == []
    assert response.failures[0].code == "TIMEOUT"


@pytest.mark.asyncio
async def test_health_reports_recent_circuit_failure() -> None:
    adapter = FakeAdapter("arxiv", error=ProviderError("RATE_LIMITED", "slow down", retryable=True))
    service = MultiSourceSearchService([adapter])

    await service.search(QuickSearchCommand(query="paper", sources=["arxiv"]))
    health = (await service.health())[0]

    assert health.healthy is False
    assert health.status == "circuit_open"
    assert health.last_failure_code == "RATE_LIMITED"
    assert health.consecutive_failures == 1


@pytest.mark.asyncio
async def test_persistent_zero_success_failures_seed_circuit() -> None:
    class CountedFailureAdapter(FakeAdapter):
        calls = 0

        async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
            self.calls += 1
            raise ProviderError("ACCESS_DENIED", "blocked", retryable=True)
            yield  # pragma: no cover

    adapter = CountedFailureAdapter("google_scholar")
    service = MultiSourceSearchService([adapter])
    service.seed_persistent_health(
        {
            "sources": [
                {
                    "source_id": adapter.capabilities.source_id,
                    "failed_attempts": 3,
                    "successes": 0,
                    "recovered_attempts": 0,
                }
            ],
            "failure_summary": [
                {
                    "source_id": adapter.capabilities.source_id,
                    "code": "ACCESS_DENIED",
                    "count": 3,
                }
            ],
        }
    )

    response = await service.search(
        QuickSearchCommand(query="audio watermark", sources=[adapter.capabilities.source_id])
    )

    assert response.failures[0].code == "CIRCUIT_OPEN"
    assert adapter.calls == 0


@pytest.mark.asyncio
async def test_browser_failure_does_not_open_provider_wide_circuit() -> None:
    adapter = FakeBrowserAdapter(
        "google", error=ProviderError("ACCESS_DENIED", "rotating proxy", retryable=True)
    )
    calls = 0
    original_search = adapter.search

    async def counted(request: SearchRequest) -> AsyncIterator[SearchResult]:
        nonlocal calls
        calls += 1
        async for result in original_search(request):
            yield result

    adapter.search = counted  # type: ignore[method-assign]
    service = MultiSourceSearchService([adapter])

    first = await service.search(QuickSearchCommand(query="first", sources=["google"]))
    second = await service.search(QuickSearchCommand(query="second", sources=["google"]))

    assert first.failures[0].code == "ACCESS_DENIED"
    assert second.failures[0].code == "ACCESS_DENIED"
    assert calls == 2


@pytest.mark.asyncio
async def test_persistent_browser_failure_does_not_seed_circuit() -> None:
    adapter = FakeBrowserAdapter(
        "google_scholar",
        error=ProviderError("ACCESS_DENIED", "rotating proxy", retryable=True),
    )
    service = MultiSourceSearchService([adapter])
    service.seed_persistent_health(
        {
            "sources": [
                {
                    "source_id": "google_scholar",
                    "failed_attempts": 20,
                    "successes": 0,
                    "recovered_attempts": 0,
                }
            ]
        }
    )

    response = await service.search(
        QuickSearchCommand(query="audio watermark", sources=["google_scholar"])
    )

    assert response.failures[0].code == "ACCESS_DENIED"


@pytest.mark.asyncio
async def test_live_failure_can_recover_exact_query_from_persisted_cache() -> None:
    adapter = FakeBrowserAdapter(
        "google", error=ProviderError("ACCESS_DENIED", "blocked route", retryable=True)
    )
    cached = paper("google", "https://example.org/cached")
    cached.channel = Channel.BROWSER
    service = MultiSourceSearchService(
        [adapter],
        stale_fallback_loader=lambda source_id, command: (
            [cached.model_copy(deep=True)]
            if source_id == "google" and command.query == "exact query"
            else []
        ),
    )

    response = await service.search(QuickSearchCommand(query="exact query", sources=["google"]))

    assert len(response.results) == 1
    assert response.failures[0].code == "STALE_CACHE_USED"
    assert response.results[0].primary.raw_payload["live_failure_code"] == "ACCESS_DENIED"


@pytest.mark.asyncio
async def test_degraded_browser_still_probes_live_before_persisted_fallback() -> None:
    adapter = FakeBrowserAdapter(
        "google", error=ProviderError("ACCESS_DENIED", "blocked route", retryable=True)
    )
    calls = 0
    original_search = adapter.search

    async def counted(request: SearchRequest) -> AsyncIterator[SearchResult]:
        nonlocal calls
        calls += 1
        async for result in original_search(request):
            yield result

    adapter.search = counted  # type: ignore[method-assign]
    cached = paper("google", "https://example.org/cached")
    cached.channel = Channel.BROWSER
    service = MultiSourceSearchService(
        [adapter],
        stale_fallback_loader=lambda source_id, command: (
            [cached.model_copy(deep=True)] if command.query == "repeated" else []
        ),
    )

    await service.search(QuickSearchCommand(query="failure one", sources=["google"]))
    await service.search(QuickSearchCommand(query="failure two", sources=["google"]))
    response = await service.search(QuickSearchCommand(query="repeated", sources=["google"]))

    assert calls == 3
    assert response.failures[0].code == "STALE_CACHE_USED"
    assert len(response.results) == 1


@pytest.mark.asyncio
async def test_records_success_failure_and_circuit_skip() -> None:
    events: list[dict] = []
    adapter = FakeAdapter("arxiv", error=ProviderError("RATE_LIMITED", "slow down", retryable=True))
    service = MultiSourceSearchService([adapter], attempt_recorder=events.append)

    await service.search(QuickSearchCommand(query="first", sources=["arxiv"]))
    await service.search(QuickSearchCommand(query="second", sources=["arxiv"]))

    assert [item["outcome"] for item in events] == ["failure", "circuit_skip"]
    assert events[0]["code"] == "RATE_LIMITED"
    assert events[0]["query_hash"] != events[1]["query_hash"]
    assert all(len(item["query_hash"]) == 64 for item in events)


@pytest.mark.asyncio
async def test_recovered_fallback_is_not_counted_as_primary_success_and_is_cached() -> None:
    events: list[dict] = []
    adapter = FakeAdapter("google", [paper("google", "https://example.org/paper")])
    adapter.results[0].raw_payload = {
        "fallback_used": True,
        "failed_attempts": ["patchright_chrome: no results"],
        "browser_engine": "ego-browser",
    }
    calls = 0
    original_search = adapter.search

    async def counted(request: SearchRequest) -> AsyncIterator[SearchResult]:
        nonlocal calls
        calls += 1
        async for result in original_search(request):
            yield result

    adapter.search = counted  # type: ignore[method-assign]
    service = MultiSourceSearchService(
        [adapter], cache_ttl_seconds=60, attempt_recorder=events.append
    )
    command = QuickSearchCommand(query="watermark", sources=["google"])

    first = await service.search(command)
    second = await service.search(command)

    assert calls == 1
    assert first.failures[0].code == "FALLBACK_USED"
    assert second.failures[0].code == "FALLBACK_USED"
    assert events[0]["outcome"] == "recovered"
    health = (await service.health())[0]
    assert health.status == "degraded"
    assert health.last_failure_code == "FALLBACK_USED"


@pytest.mark.asyncio
async def test_index_fallback_without_attempt_list_is_reported() -> None:
    adapter = FakeAdapter("google_scholar", [paper("crossref", "https://doi.org/10.1/x")])
    adapter.results[0].raw_payload = {
        "fallback_used": True,
        "fallback_path": "crossref_live_academic_index",
        "scholar_failure_code": "ACCESS_DENIED",
    }
    service = MultiSourceSearchService([adapter])

    response = await service.search(
        QuickSearchCommand(query="watermark", sources=["google_scholar"])
    )

    assert response.failures[0].code == "FALLBACK_USED"
    assert "crossref_live_academic_index: ACCESS_DENIED" in response.failures[0].message


@pytest.mark.asyncio
async def test_rate_limit_start_times_are_serialized_even_with_provider_concurrency() -> None:
    class ConcurrentAdapter(FakeAdapter):
        min_interval_seconds = 0.02

        @property
        def capabilities(self) -> ProviderCapabilities:
            return ProviderCapabilities(
                source_id=self.source_id,
                adapter_id=f"{self.source_id}_api",
                category=SourceCategory.ACADEMIC,
                channel=Channel.API,
                max_concurrency=3,
            )

        async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
            starts.append(monotonic())
            yield paper(self.source_id, f"https://example.org/{request.query}")

    starts: list[float] = []
    service = MultiSourceSearchService([ConcurrentAdapter("openalex")])

    await asyncio.gather(
        *(service.search(QuickSearchCommand(query=str(i), sources=["openalex"])) for i in range(3))
    )

    assert len(starts) == 3
    assert starts[1] - starts[0] >= 0.015
    assert starts[2] - starts[1] >= 0.015


@pytest.mark.asyncio
async def test_transient_network_errors_require_four_failures_before_circuit_opens() -> None:
    class CountingNetworkFailureAdapter(FakeAdapter):
        calls = 0

        async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
            self.calls += 1
            raise ProviderError("NETWORK_ERROR", "connection reset", retryable=True)
            yield  # pragma: no cover

    adapter = CountingNetworkFailureAdapter("github")
    service = MultiSourceSearchService([adapter])

    for i in range(4):
        response = await service.search(QuickSearchCommand(query=f"q-{i}", sources=["github"]))
        assert response.failures[0].code == "NETWORK_ERROR"
    assert adapter.calls == 4

    blocked = await service.search(QuickSearchCommand(query="q-4", sources=["github"]))
    assert blocked.failures[0].code == "CIRCUIT_OPEN"
    assert adapter.calls == 4


@pytest.mark.asyncio
async def test_search_normalizes_source_aliases_before_dispatch() -> None:
    google = FakeBrowserAdapter(
        "google",
        results=[
            SearchResult(
                source_id="google",
                adapter_id="google_chrome",
                channel=Channel.BROWSER,
                result_type="web_page",
                title="Python asyncio docs",
                url="https://docs.python.org/3/library/asyncio.html",
            )
        ],
    )
    ddg = FakeBrowserAdapter(
        "duckduckgo",
        results=[
            SearchResult(
                source_id="duckduckgo",
                adapter_id="duckduckgo_chrome",
                channel=Channel.BROWSER,
                result_type="web_page",
                title="RealPython asyncio",
                url="https://realpython.com/async-io-python/",
            )
        ],
    )
    service = MultiSourceSearchService([google, ddg])

    response = await service.search(
        QuickSearchCommand(query="asyncio", sources=["google_browser", "ddgs", "ddg"])
    )

    assert response.failures == []
    assert [item.primary.source_id for item in response.results] == ["google", "duckduckgo"]


def test_extract_site_hosts_and_select_default_sources() -> None:
    assert extract_site_hosts("site:item.jd.com/100012.html 机械键盘") == ["item.jd.com"]
    assert extract_site_hosts("ruff", domain="https://GitHub.com/astral-sh/ruff") == ["github.com"]

    assert select_default_sources("site:item.jd.com 机械键盘 价格") == [
        "keenable",
        "google",
        "duckduckgo",
    ]
    assert select_default_sources("site:github.com/astral-sh/ruff") == [
        "github",
        "keenable",
        "google",
        "duckduckgo",
    ]
    assert select_default_sources("site:arxiv.org/abs/1706.03762") == [
        "arxiv",
        "keenable",
        "google",
        "duckduckgo",
    ]
    assert select_default_sources("astral-sh/ruff python linter") == [
        "keenable",
        "google",
        "duckduckgo",
        "github",
    ]
    assert select_default_sources("audio watermark detection paper") == [
        "keenable",
        "google",
        "duckduckgo",
        "openalex",
        "crossref",
        "arxiv",
    ]
    assert select_default_sources("机械键盘 价格 推荐") == ["keenable", "google", "duckduckgo"]


@pytest.mark.asyncio
async def test_search_skips_domain_ineligible_sources_when_site_present() -> None:
    class DomainFilterBrowserAdapter(FakeBrowserAdapter):
        def __init__(self, source_id: str) -> None:
            super().__init__(source_id)
            self.calls = 0

        @property
        def capabilities(self) -> ProviderCapabilities:
            return ProviderCapabilities(
                source_id=self.source_id,
                adapter_id=f"{self.source_id}_browser",
                category=SourceCategory.WEB,
                channel=Channel.BROWSER,
                supports_domain_filter=True,
            )

        async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
            self.calls += 1
            yield paper(self.source_id, f"https://example.org/{self.source_id}")

    class CountingApiAdapter(FakeAdapter):
        def __init__(self, source_id: str) -> None:
            super().__init__(source_id)
            self.calls = 0

        async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
            self.calls += 1
            yield paper(self.source_id, f"https://example.org/{self.source_id}")

    google = DomainFilterBrowserAdapter("google")
    ddg = DomainFilterBrowserAdapter("duckduckgo")
    github = CountingApiAdapter("github")
    arxiv = CountingApiAdapter("arxiv")
    openalex = CountingApiAdapter("openalex")
    service = MultiSourceSearchService([google, ddg, github, arxiv, openalex])

    await service.search(
        QuickSearchCommand(
            query="site:item.jd.com keyboard",
            sources=["google", "duckduckgo", "github", "arxiv", "openalex"],
        )
    )
    assert google.calls == 1
    assert ddg.calls == 1
    assert github.calls == 0
    assert arxiv.calls == 0
    assert openalex.calls == 0

    await service.search(
        QuickSearchCommand(
            query="site:github.com ruff",
            sources=["google", "github", "arxiv"],
        )
    )
    assert google.calls == 2
    assert github.calls == 1
    assert arxiv.calls == 0

    await service.search(QuickSearchCommand(query="site:item.jd.com keyboard", sources=["arxiv"]))
    assert arxiv.calls == 1


@pytest.mark.asyncio
async def test_rewrite_query_for_native_source_and_service_rewriting() -> None:
    assert (
        rewrite_query_for_native_source("site:github.com/astral-sh/ruff", "github")
        == "astral-sh/ruff"
    )
    assert (
        rewrite_query_for_native_source("site:github.com/astral-sh/ruff/issues linter", "github")
        == "astral-sh/ruff linter"
    )
    assert (
        rewrite_query_for_native_source(
            "site:huggingface.co/datasets/mozilla-foundation/common_voice_17_0",
            "huggingface",
        )
        == "mozilla-foundation/common_voice_17_0"
    )
    assert (
        rewrite_query_for_native_source("site:arxiv.org/pdf/1706.03762.pdf", "arxiv")
        == "1706.03762"
    )
    assert (
        rewrite_query_for_native_source(
            "site:developer.mozilla.org/en-US/docs/Web/API/Fetch_API", "mdn"
        )
        == "API Fetch_API"
    )
    assert rewrite_query_for_native_source("site:github.com", "github") == "github"

    seen_queries: dict[str, list[str]] = {"google": [], "github": []}

    class RecordingBrowser(FakeBrowserAdapter):
        @property
        def capabilities(self) -> ProviderCapabilities:
            return ProviderCapabilities(
                source_id=self.source_id,
                adapter_id=f"{self.source_id}_browser",
                category=SourceCategory.WEB,
                channel=Channel.BROWSER,
                supports_domain_filter=True,
            )

        async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
            seen_queries[self.source_id].append(request.query)
            yield paper(self.source_id, f"https://github.com/astral-sh/ruff#{self.source_id}")

    class RecordingApi(FakeAdapter):
        async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
            seen_queries[self.source_id].append(request.query)
            yield paper(self.source_id, f"https://github.com/astral-sh/ruff#{self.source_id}")

    service = MultiSourceSearchService(
        [RecordingBrowser("google"), RecordingApi("github"), RecordingApi("arxiv")]
    )
    await service.search(
        QuickSearchCommand(
            query="site:github.com/astral-sh/ruff",
            sources=["google", "github", "arxiv"],
        )
    )
    assert seen_queries["google"] == ["site:github.com/astral-sh/ruff"]
    assert seen_queries["github"] == ["astral-sh/ruff"]


@pytest.mark.asyncio
async def test_fast_tail_skips_slow_browser_without_tripping_circuit() -> None:
    class DelayedAdapter(FakeAdapter):
        def __init__(self, source_id: str, delay: float, results: list[SearchResult]) -> None:
            super().__init__(source_id, results=results)
            self.delay = delay

        async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
            await asyncio.sleep(self.delay)
            for item in self.results:
                yield item

    class DelayedBrowser(FakeBrowserAdapter):
        def __init__(self, source_id: str, delay: float, results: list[SearchResult]) -> None:
            super().__init__(source_id, results=results)
            self.delay = delay

        async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
            await asyncio.sleep(self.delay)
            for item in self.results:
                yield item

    api_results = [
        SearchResult(
            source_id="keenable",
            adapter_id="keenable_api",
            channel=Channel.API,
            result_type="web_page",
            title=f"r{i}",
            url=f"https://example.org/k/{i}",
        )
        for i in range(5)
    ]
    browser_results = [
        SearchResult(
            source_id="google",
            adapter_id="google_browser",
            channel=Channel.BROWSER,
            result_type="web_page",
            title="g1",
            url="https://example.org/g/1",
        )
    ]
    service = MultiSourceSearchService(
        [
            DelayedAdapter("keenable", 0.01, api_results),
            DelayedBrowser("google", 0.6, browser_results),
        ],
        fast_tail_seconds=0.05,
        cache_ttl_seconds=0,
    )
    started = monotonic()
    response = await service.search(
        QuickSearchCommand(
            query="tail test", sources=["keenable", "google"], max_results_per_source=5
        )
    )
    elapsed = monotonic() - started
    assert elapsed < 0.4
    assert len(response.results) == 5
    assert len(response.failures) == 1
    assert response.failures[0].code == "FAST_TAIL_SKIPPED"
    assert response.failures[0].source_id == "google"
    google_health = {h.source_id: h for h in await service.health()}["google"]
    assert not google_health.circuit_open
    assert google_health.consecutive_failures == 0


@pytest.mark.asyncio
async def test_fast_tail_respects_strict_wait_and_browser_only() -> None:
    class DelayedAdapter(FakeAdapter):
        def __init__(self, source_id: str, delay: float, results: list[SearchResult]) -> None:
            super().__init__(source_id, results=results)
            self.delay = delay

        async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
            await asyncio.sleep(self.delay)
            for item in self.results:
                yield item

    class DelayedBrowser(FakeBrowserAdapter):
        def __init__(self, source_id: str, delay: float, results: list[SearchResult]) -> None:
            super().__init__(source_id, results=results)
            self.delay = delay

        async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
            await asyncio.sleep(self.delay)
            for item in self.results:
                yield item

    api_results = [
        SearchResult(
            source_id="keenable",
            adapter_id="keenable_api",
            channel=Channel.API,
            result_type="web_page",
            title=f"r{i}",
            url=f"https://example.org/k2/{i}",
        )
        for i in range(5)
    ]
    browser_results = [
        SearchResult(
            source_id="google",
            adapter_id="google_browser",
            channel=Channel.BROWSER,
            result_type="web_page",
            title="g1",
            url="https://example.org/g2/1",
        )
    ]
    service = MultiSourceSearchService(
        [
            DelayedAdapter("keenable", 0.01, api_results),
            DelayedBrowser("google", 0.12, browser_results),
        ],
        fast_tail_seconds=0.03,
        cache_ttl_seconds=0,
    )
    strict = await service.search(
        QuickSearchCommand(
            query="strict test",
            sources=["keenable", "google"],
            max_results_per_source=5,
            strict_wait=True,
        )
    )
    assert len(strict.results) == 6
    assert strict.failures == []

    browser_only = await service.search(
        QuickSearchCommand(
            query="browser only",
            sources=["google"],
            max_results_per_source=5,
        )
    )
    assert len(browser_only.results) == 1
    assert browser_only.failures == []
