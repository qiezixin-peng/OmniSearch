from uuid import uuid4

import httpx
import pytest

from omnisearch.domain.models import SearchRequest
from omnisearch.fetchers import ContentFetcher, FetchedDocument
from omnisearch.providers.api import OpenAlexAdapter
from omnisearch.providers.base import ProviderError
from omnisearch.providers.browser import (
    BraveBrowserAdapter,
    DuckDuckGoBrowserAdapter,
    GoogleBrowserAdapter,
    GooglePatentsBrowserAdapter,
    GoogleScholarBrowserAdapter,
    RedditBrowserAdapter,
    XBrowserAdapter,
    YouTubeBrowserAdapter,
)


class FakeFetcher(ContentFetcher):
    def __init__(self, source: str) -> None:
        self.source = source

    async def fetch(self, request):
        return FetchedDocument(
            url=request.url,
            final_url=request.url,
            mode=request.mode,
            status_code=200,
            markdown="",
            raw_html=self.source,
            metadata={"engine": "fake"},
        )


def search_request() -> SearchRequest:
    return SearchRequest(query_id=uuid4(), query="audio watermark", max_results=5)


@pytest.mark.asyncio
async def test_google_result_parser() -> None:
    source = """<html><body><div><a href="https://example.org/paper">
    <h3>Important Paper</h3></a></div></body></html>"""
    fetcher = FakeFetcher(source)
    adapter = GoogleBrowserAdapter(
        chrome_fetcher=fetcher,
        ego_fetcher=fetcher,
        chrome_user_data_dir="C:/dedicated",
    )
    results = [item async for item in adapter.search(search_request())]
    assert results[0].title == "Important Paper"
    assert str(results[0].url) == "https://example.org/paper"


def test_google_restrictive_query_rotates_managed_route_before_relaxed_retry() -> None:
    chrome = FakeFetcher("")
    ego = FakeFetcher("")
    adapter = GoogleBrowserAdapter(
        chrome_fetcher=chrome,
        ego_fetcher=ego,
        chrome_user_data_dir="C:/dedicated",
    )
    request = SearchRequest(
        query_id=uuid4(),
        query="site:cloud.google.com/free Google Cloud credits",
        max_results=5,
    )

    attempts = adapter._attempts(request)

    assert len(attempts) == 3
    assert attempts[0][1] is ego
    assert attempts[1][1] is chrome
    assert "site%3Acloud.google.com%2Ffree" in attempts[1][0]
    assert attempts[2][1] is chrome
    assert "site%3A" not in attempts[2][0]
    assert "Google+Cloud+credits" in attempts[2][0]


def test_google_prefers_scrapling_regional_frontends_when_available() -> None:
    class NamedFetcher(FakeFetcher):
        backend_name = "scrapling_chrome"

    chrome = FakeFetcher("")
    stealth = NamedFetcher("")
    adapter = GoogleBrowserAdapter(
        chrome_fetcher=chrome,
        browser_fallback_fetchers=(stealth,),
        ego_fetcher=chrome,
        chrome_user_data_dir="C:/dedicated",
    )

    attempts = adapter._attempts(search_request())

    assert len(attempts) == 2
    assert all(fetcher is stealth for _, fetcher, _ in attempts)
    assert all(mode.value == "chrome_managed" for _, _, mode in attempts)
    assert "google.com.hk" in attempts[0][0]
    assert "google.co.jp" in attempts[1][0]
    assert "num=10" in attempts[0][0]
    assert sum(
        adapter._timeout_for_attempt(fetcher, mode) + 3_000
        for _, fetcher, mode in attempts
    ) == 34_000


@pytest.mark.asyncio
async def test_google_retries_after_challenge_using_rotated_managed_route() -> None:
    rotations: list[str] = []

    class EmptyEgo(FakeFetcher):
        pass

    class ChallengeThenSuccess(ContentFetcher):
        calls = 0

        async def fetch(self, request):
            self.calls += 1
            source = (
                "<html>Our systems have detected unusual traffic</html>"
                if self.calls == 1
                else '<a href="https://cloud.google.com/free"><h3>Google Cloud Free</h3></a>'
            )
            return FetchedDocument(
                url=request.url,
                final_url=request.url,
                mode=request.mode,
                status_code=200,
                markdown="",
                raw_html=source,
                metadata={"engine": "fake"},
            )

    chrome = ChallengeThenSuccess()
    adapter = GoogleBrowserAdapter(
        chrome_fetcher=chrome,
        ego_fetcher=EmptyEgo("<html>No matching results</html>"),
        chrome_user_data_dir="C:/dedicated",
        route_rotator=lambda reason: rotations.append(reason) or "alternate",
    )
    request = SearchRequest(
        query_id=uuid4(),
        query="site:cloud.google.com/free Google Cloud credits",
        max_results=5,
    )

    results = [item async for item in adapter.search(request)]

    assert chrome.calls == 2
    assert rotations == ["google:access_denied"]
    assert str(results[0].url) == "https://cloud.google.com/free"
    assert results[0].raw_payload["fallback_used"] is True


@pytest.mark.asyncio
async def test_browser_discovery_classifies_repository_url_as_code_evidence() -> None:
    source = """<a href="https://github.com/facebookresearch/audioseal">
    <h3>AudioSeal repository</h3></a>"""
    fetcher = FakeFetcher(source)
    adapter = GoogleBrowserAdapter(
        chrome_fetcher=fetcher,
        ego_fetcher=fetcher,
        chrome_user_data_dir="C:/dedicated",
    )

    results = [item async for item in adapter.search(search_request())]

    assert results[0].result_type == "repository"


@pytest.mark.asyncio
async def test_duckduckgo_redirect_and_snippet_parser() -> None:
    source = """<html><body><div class="result results_links">
    <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Frepo">
    Useful Repository</a><a class="result__snippet">Implementation details</a>
    </div></body></html>"""
    fetcher = FakeFetcher(source)
    adapter = DuckDuckGoBrowserAdapter(
        chrome_fetcher=fetcher,
        ego_fetcher=fetcher,
        chrome_user_data_dir="C:/dedicated",
    )
    results = [item async for item in adapter.search(search_request())]
    assert str(results[0].url) == "https://example.org/repo"
    assert results[0].snippet == "Implementation details"
    assert adapter._search_urls(search_request())[0].startswith(
        "https://lite.duckduckgo.com/lite/"
    )


@pytest.mark.asyncio
async def test_duckduckgo_lite_result_parser() -> None:
    source = """<html><body><a class="result-link"
    href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Fpaper">
    Useful Paper</a></body></html>"""
    fetcher = FakeFetcher(source)
    adapter = DuckDuckGoBrowserAdapter(
        chrome_fetcher=fetcher,
        ego_fetcher=fetcher,
        chrome_user_data_dir="C:/dedicated",
    )

    results = [item async for item in adapter.search(search_request())]

    assert results[0].title == "Useful Paper"
    assert str(results[0].url) == "https://example.org/paper"


@pytest.mark.asyncio
async def test_browser_search_falls_back_to_ego() -> None:
    class BrokenFetcher(ContentFetcher):
        async def fetch(self, request):
            raise RuntimeError("Chrome unavailable")

    ego = FakeFetcher('<a href="https://example.org" class="result__a">Fallback result</a>')
    adapter = DuckDuckGoBrowserAdapter(
        chrome_fetcher=BrokenFetcher(),
        ego_fetcher=ego,
        chrome_user_data_dir="C:/dedicated",
    )
    results = [item async for item in adapter.search(search_request())]
    assert results[0].raw_payload["browser_engine"] == "fake"
    assert results[0].channel.value == "browser"


@pytest.mark.asyncio
async def test_duckduckgo_reaches_camoufox_after_lighter_backends_fail() -> None:
    calls: list[str] = []

    class BrokenFetcher(ContentFetcher):
        async def fetch(self, request):
            calls.append("patchright")
            raise RuntimeError("Chrome unavailable")

    class CamoufoxFake(FakeFetcher):
        backend_name = "camoufox"

        async def fetch(self, request):
            calls.append("camoufox")
            document = await super().fetch(request)
            document.metadata["engine"] = self.backend_name
            return document

    class BrokenEgo(ContentFetcher):
        async def fetch(self, request):
            calls.append("ego")
            raise RuntimeError("Ego unavailable")

    fallback = CamoufoxFake(
        '<a href="https://example.org" class="result__a">Fallback result</a>'
    )
    adapter = DuckDuckGoBrowserAdapter(
        chrome_fetcher=BrokenFetcher(),
        browser_fallback_fetchers=(fallback,),
        ego_fetcher=BrokenEgo(),
        chrome_user_data_dir="C:/dedicated",
    )
    results = [item async for item in adapter.search(search_request())]

    assert calls == ["ego", "patchright", "camoufox"]
    assert results[0].raw_payload["browser_engine"] == "camoufox"
    assert results[0].raw_payload["fallback_used"] is True


def test_duckduckgo_attempts_diversify_endpoint_and_backend_early() -> None:
    class NamedFetcher(FakeFetcher):
        def __init__(self, name: str) -> None:
            super().__init__("")
            self.backend_name = name

    chrome = NamedFetcher("patchright_chrome")
    camoufox = NamedFetcher("camoufox")
    ego = NamedFetcher("ego")
    adapter = DuckDuckGoBrowserAdapter(
        chrome_fetcher=chrome,
        browser_fallback_fetchers=(camoufox,),
        ego_fetcher=ego,
        chrome_user_data_dir="C:/dedicated",
    )

    attempts = adapter._attempts(search_request())

    assert len(attempts) == 3
    assert "duckduckgo.com/?" in attempts[0][0]
    assert attempts[0][1] is ego
    assert attempts[1][1] is chrome
    assert attempts[2][1] is camoufox
    assert adapter.min_interval_seconds == 5.0


def test_duckduckgo_scrapling_chain_fits_source_latency_budget() -> None:
    class NamedFetcher(FakeFetcher):
        def __init__(self, name: str) -> None:
            super().__init__("")
            self.backend_name = name

    chrome = NamedFetcher("patchright_chrome")
    scrapling = NamedFetcher("scrapling_chrome")
    ego = NamedFetcher("ego")
    adapter = DuckDuckGoBrowserAdapter(
        chrome_fetcher=chrome,
        browser_fallback_fetchers=(scrapling,),
        ego_fetcher=ego,
        chrome_user_data_dir="C:/dedicated",
    )

    attempts = adapter._attempts(search_request())

    assert [mode.value for _, _, mode in attempts] == [
        "http",
        "chrome_managed",
        "chrome_managed",
    ]
    assert all(fetcher is scrapling for _, fetcher, _ in attempts)
    total_outer_budget_ms = sum(
        adapter._timeout_for_attempt(fetcher, mode) + 3_000
        for _, fetcher, mode in attempts
    )
    assert total_outer_budget_ms == 29_500

    scoped = SearchRequest(
        query_id=uuid4(),
        query="audio watermark",
        domain="example.org",
        max_results=5,
    )
    scoped_attempts = adapter._attempts(scoped)
    assert [mode.value for _, _, mode in scoped_attempts] == [
        "http",
        "http",
        "chrome_managed",
    ]
    assert all(fetcher is scrapling for _, fetcher, _ in scoped_attempts)
    scoped_budget_ms = sum(
        adapter._timeout_for_attempt(fetcher, mode) + 3_000
        for _, fetcher, mode in scoped_attempts
    )
    assert scoped_budget_ms == 26_000


@pytest.mark.asyncio
async def test_managed_browser_profile_follows_sticky_route() -> None:
    route = ["node-a"]
    fetcher = FakeFetcher("")
    adapter = GoogleBrowserAdapter(
        chrome_fetcher=fetcher,
        ego_fetcher=fetcher,
        chrome_user_data_dir="C:/dedicated",
        route_identity=lambda: route[0],
    )

    first = await adapter._managed_profile_dir()
    route[0] = "node-b"
    second = await adapter._managed_profile_dir()

    assert first != second
    assert first.startswith(str(adapter.chrome_user_data_dir))
    assert "node-a" not in first


def test_duckduckgo_scoped_query_uses_relaxed_discovery_and_filters_scope() -> None:
    class NamedFetcher(FakeFetcher):
        backend_name = "scrapling_chrome"

    fetcher = NamedFetcher("")
    adapter = DuckDuckGoBrowserAdapter(
        chrome_fetcher=fetcher,
        browser_fallback_fetchers=(fetcher,),
        ego_fetcher=fetcher,
        chrome_user_data_dir="C:/dedicated",
    )
    request = SearchRequest(
        query_id=uuid4(),
        query="music dashboard site:pinterest.com/pin",
        max_results=5,
    )

    attempts = adapter._attempts(request)

    assert "site%3A" not in attempts[0][0]
    assert "pinterest+pin" in attempts[0][0]
    assert "site%3Apinterest.com%2Fpin" in attempts[1][0]
    candidates = [
        {"title": "Pin", "url": "https://www.pinterest.com/pin/123/"},
        {"title": "Ideas", "url": "https://www.pinterest.com/ideas/music/"},
        {"title": "Other", "url": "https://example.org/pin/123/"},
    ]
    assert adapter._filter_candidates(candidates, request, attempts[0][0]) == [candidates[0]]


@pytest.mark.asyncio
async def test_google_scholar_parser_preserves_paper_snippet() -> None:
    source = """<html><body><div class="gs_ri">
    <h3 class="gs_rt"><a href="https://example.org/paper.pdf">Neural Watermark</a></h3>
    <div class="gs_rs">A robust detection and localization method.</div>
    </div></body></html>"""
    fetcher = FakeFetcher(source)
    adapter = GoogleScholarBrowserAdapter(
        chrome_fetcher=fetcher,
        ego_fetcher=fetcher,
        chrome_user_data_dir="C:/dedicated",
    )

    results = [item async for item in adapter.search(search_request())]

    assert results[0].result_type == "paper"
    assert results[0].snippet == "A robust detection and localization method."


@pytest.mark.asyncio
async def test_google_scholar_cools_off_official_probe_but_keeps_live_index() -> None:
    class ChallengeFetcher(FakeFetcher):
        calls = 0

        async def fetch(self, request):
            self.calls += 1
            return await super().fetch(request)

    async def index_handler(incoming: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": "https://openalex.org/W1",
                        "display_name": "Audio Watermarking",
                        "type": "article",
                        "doi": "https://doi.org/10.1000/example",
                        "authorships": [],
                    }
                ]
            },
        )

    challenge = ChallengeFetcher("<div class='g-recaptcha'>challenge</div>")
    async with httpx.AsyncClient(transport=httpx.MockTransport(index_handler)) as client:
        adapter = GoogleScholarBrowserAdapter(
            chrome_fetcher=challenge,
            ego_fetcher=challenge,
            chrome_user_data_dir="C:/dedicated",
            index_fallback=OpenAlexAdapter(client=client),
        )
        first = [item async for item in adapter.search(search_request())]
        second = [item async for item in adapter.search(search_request())]

    assert challenge.calls == 2
    assert first[0].raw_payload["fallback_path"] == "openalex_live_academic_index"
    assert second[0].raw_payload["fallback_path"] == "openalex_live_academic_index"


def test_google_patents_parser_accepts_scrapling_wrapped_xhr_json() -> None:
    source = """<html><body><p>{"results":{"cluster":[{"result":[{
      "id":"patent/US123B2/en","patent":{"title":" <b>Audio watermark</b>",
      "snippet":"Robust <b>localization</b> method"}}]}]}}</p></body></html>"""
    fetcher = FakeFetcher("")
    adapter = GooglePatentsBrowserAdapter(
        chrome_fetcher=fetcher,
        ego_fetcher=fetcher,
        chrome_user_data_dir="C:/dedicated",
    )

    results = adapter._parse(source)

    assert results[0]["title"] == "Audio watermark"
    assert results[0]["external_id"] == "US123B2"


@pytest.mark.asyncio
async def test_google_patents_parser_resolves_state_modifier_result() -> None:
    source = """<search-result-item><article class="result">
    <state-modifier data-result="patent/US8923548B2/en">
    <a><h3>Watermark extraction</h3></a></state-modifier>
    <div class="abstract"><div class="flex"><raw-html>Inventor</raw-html>
    <raw-html>Detailed patent abstract.</raw-html></div></div>
    </article></search-result-item>"""
    fetcher = FakeFetcher(source)
    adapter = GooglePatentsBrowserAdapter(
        chrome_fetcher=fetcher,
        ego_fetcher=fetcher,
        chrome_user_data_dir="C:/dedicated",
    )

    results = [item async for item in adapter.search(search_request())]

    assert str(results[0].url) == "https://patents.google.com/patent/US8923548B2/en"
    assert results[0].external_identifiers == {"patent": "US8923548B2"}
    assert results[0].result_type == "patent"


@pytest.mark.asyncio
async def test_x_browser_parser_supports_authenticated_rendered_timeline() -> None:
    source = """<article data-testid="tweet">
    <a href="/researcher/status/123"><time>now</time></a>
    <div data-testid="tweetText">Primary technical announcement</div>
    </article>"""
    fetcher = FakeFetcher(source)
    adapter = XBrowserAdapter(
        chrome_fetcher=fetcher,
        ego_fetcher=fetcher,
        chrome_user_data_dir="C:/dedicated",
    )

    results = [item async for item in adapter.search(search_request())]

    assert results[0].source_id == "x"
    assert results[0].snippet == "Primary technical announcement"
    assert results[0].external_identifiers == {"x_post_id": "123"}


@pytest.mark.asyncio
async def test_x_browser_parser_accepts_indexed_post_fallback() -> None:
    source = """<a href="https://x.com/researcher/status/456">
    <h3>Indexed primary announcement</h3></a>"""
    fetcher = FakeFetcher(source)
    adapter = XBrowserAdapter(
        chrome_fetcher=fetcher,
        ego_fetcher=fetcher,
        chrome_user_data_dir="C:/dedicated",
    )

    results = [item async for item in adapter.search(search_request())]

    assert str(results[0].url) == "https://x.com/researcher/status/456"
    assert results[0].external_identifiers == {"x_post_id": "456"}


@pytest.mark.asyncio
async def test_x_prefers_stable_indexed_search_before_authenticated_session() -> None:
    calls: list[tuple[str, str]] = []

    class EmptyFetcher(FakeFetcher):
        async def fetch(self, request):
            calls.append((request.mode.value, str(request.url)))
            return await super().fetch(request)

    class IndexedOnlyFetcher(ContentFetcher):
        async def fetch(self, request):
            url = str(request.url)
            calls.append((request.mode.value, url))
            source = (
                '<a href="https://x.com/researcher/status/789"><h3>Indexed post</h3></a>'
                if "duckduckgo.com/" in url
                else "<html><body>No posts</body></html>"
            )
            return FetchedDocument(
                url=request.url,
                final_url=request.url,
                mode=request.mode,
                status_code=200,
                markdown="",
                raw_html=source,
                metadata={"engine": "fake"},
            )

    empty = EmptyFetcher("<html><body>No posts</body></html>")
    indexed = IndexedOnlyFetcher()
    adapter = XBrowserAdapter(
        chrome_fetcher=indexed,
        ego_fetcher=empty,
        chrome_user_data_dir="C:/dedicated",
    )

    results = [item async for item in adapter.search(search_request())]

    assert len(calls) == 1
    assert calls[0][0] == "chrome_managed"
    assert calls[0][1].startswith("https://duckduckgo.com/")
    assert results[0].external_identifiers == {"x_post_id": "789"}


@pytest.mark.asyncio
async def test_brave_browser_parser_extracts_external_results() -> None:
    source = """<div class="snippet" data-type="web">
    <a href="https://example.org/research"><div class="title">Primary research</div></a>
    <div class="description">Technical details</div></div>"""
    fetcher = FakeFetcher(source)
    adapter = BraveBrowserAdapter(
        chrome_fetcher=fetcher, ego_fetcher=fetcher, chrome_user_data_dir="C:/dedicated"
    )

    results = [item async for item in adapter.search(search_request())]

    assert str(results[0].url) == "https://example.org/research"
    assert results[0].snippet == "Technical details"


@pytest.mark.asyncio
async def test_reddit_browser_parser_accepts_indexed_redirect() -> None:
    source = """<a class="result__a"
    href="https://duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.reddit.com%2Fr%2Ftest%2Fcomments%2Fabc%2Ftopic%2F">
    Useful discussion</a>"""
    fetcher = FakeFetcher(source)
    adapter = RedditBrowserAdapter(
        chrome_fetcher=fetcher, ego_fetcher=fetcher, chrome_user_data_dir="C:/dedicated"
    )

    results = [item async for item in adapter.search(search_request())]

    assert results[0].source_id == "reddit"
    assert "/comments/abc/" in str(results[0].url)


@pytest.mark.asyncio
async def test_youtube_browser_parser_extracts_video_id() -> None:
    source = """<a id="video-title" href="/watch?v=abc123" title="Technical talk">
    Technical talk</a>"""
    fetcher = FakeFetcher(source)
    adapter = YouTubeBrowserAdapter(
        chrome_fetcher=fetcher, ego_fetcher=fetcher, chrome_user_data_dir="C:/dedicated"
    )

    results = [item async for item in adapter.search(search_request())]

    assert results[0].external_identifiers == {"youtube_video_id": "abc123"}


@pytest.mark.asyncio
async def test_youtube_uses_indexed_google_without_opening_direct_ego_session() -> None:
    class IndexedFetcher(ContentFetcher):
        async def fetch(self, request):
            source = (
                '<a href="https://www.youtube.com/watch?v=indexed" title="Indexed talk">x</a>'
                if "google.com/search" in str(request.url)
                else "<html><body>No videos</body></html>"
            )
            return FetchedDocument(
                url=request.url,
                final_url=request.url,
                mode=request.mode,
                status_code=200,
                markdown="",
                raw_html=source,
                metadata={"engine": "fake"},
            )

    class ForbiddenEgo(ContentFetcher):
        async def fetch(self, request):
            raise AssertionError("direct YouTube Ego session should not be needed")

    adapter = YouTubeBrowserAdapter(
        chrome_fetcher=IndexedFetcher(),
        ego_fetcher=ForbiddenEgo(),
        chrome_user_data_dir="C:/dedicated",
    )

    results = [item async for item in adapter.search(search_request())]

    assert results[0].external_identifiers == {"youtube_video_id": "indexed"}


@pytest.mark.asyncio
async def test_youtube_accepts_duckduckgo_index_redirects() -> None:
    source = """<a href="https://duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3Dabc789">
    <h3>Indexed video</h3></a>"""
    fetcher = FakeFetcher(source)
    adapter = YouTubeBrowserAdapter(
        chrome_fetcher=fetcher,
        ego_fetcher=fetcher,
        chrome_user_data_dir="C:/dedicated",
    )

    results = [item async for item in adapter.search(search_request())]

    assert results[0].external_identifiers == {"youtube_video_id": "abc789"}


@pytest.mark.asyncio
async def test_browser_challenge_is_reported_as_access_denied() -> None:
    class ChallengeFetcher(ContentFetcher):
        calls = 0

        async def fetch(self, request):
            self.calls += 1
            return FetchedDocument(
                url=request.url,
                final_url=request.url,
                mode=request.mode,
                status_code=429,
                markdown="",
                raw_html="<html>Our systems have detected unusual traffic</html>",
                metadata={"engine": "fake"},
            )

    fetcher = ChallengeFetcher()
    adapter = GoogleScholarBrowserAdapter(
        chrome_fetcher=fetcher, ego_fetcher=fetcher, chrome_user_data_dir="C:/dedicated"
    )

    with pytest.raises(ProviderError) as raised:
        _ = [item async for item in adapter.search(search_request())]

    assert raised.value.code == "ACCESS_DENIED"
    assert fetcher.calls == 2


@pytest.mark.asyncio
async def test_google_confirmed_zero_results_returns_empty_without_failing() -> None:
    class CountingEmptyGoogle(ContentFetcher):
        backend_name = "scrapling_chrome"
        calls = 0

        async def fetch(self, request):
            self.calls += 1
            return FetchedDocument(
                url=request.url,
                final_url="https://www.google.com.hk/search?q=nonexistent",
                mode=request.mode,
                status_code=200,
                markdown="",
                raw_html=(
                    '<html><body><div id="topstuff">'
                    "找不到和您的查询相符的网页。</div></body></html>"
                ),
                metadata={"engine": "scrapling"},
            )

    stealth = CountingEmptyGoogle()
    adapter = GoogleBrowserAdapter(
        chrome_fetcher=FakeFetcher(""),
        browser_fallback_fetchers=(stealth,),
        ego_fetcher=FakeFetcher(""),
        chrome_user_data_dir="C:/dedicated",
    )

    results = [item async for item in adapter.search(search_request())]

    assert results == []
    assert stealth.calls == 1


@pytest.mark.asyncio
async def test_duckduckgo_confirmed_zero_results_returns_empty_without_failing() -> None:
    class CountingEmptyDdg(ContentFetcher):
        backend_name = "scrapling_chrome"
        calls = 0

        async def fetch(self, request):
            self.calls += 1
            return FetchedDocument(
                url=request.url,
                final_url="https://lite.duckduckgo.com/lite/?q=nonexistent",
                mode=request.mode,
                status_code=200,
                markdown="",
                raw_html="<html><body><div class='results'>No results.</div></body></html>",
                metadata={"engine": "scrapling"},
            )

    scrapling = CountingEmptyDdg()
    adapter = DuckDuckGoBrowserAdapter(
        chrome_fetcher=FakeFetcher(""),
        browser_fallback_fetchers=(scrapling,),
        ego_fetcher=FakeFetcher(""),
        chrome_user_data_dir="C:/dedicated",
    )

    results = [item async for item in adapter.search(search_request())]

    assert results == []
    assert scrapling.calls == 1
    assert adapter.managed_browser_bypass_system_proxy is False


@pytest.mark.asyncio
async def test_browser_timeouts_report_clear_timeout_code_and_message() -> None:
    class TimeoutFetcher(ContentFetcher):
        backend_name = "scrapling_chrome"

        async def fetch(self, request):
            raise TimeoutError()

    timeout_fetcher = TimeoutFetcher()
    adapter = GoogleBrowserAdapter(
        chrome_fetcher=timeout_fetcher,
        browser_fallback_fetchers=(timeout_fetcher,),
        ego_fetcher=timeout_fetcher,
        chrome_user_data_dir="C:/dedicated",
    )

    with pytest.raises(ProviderError) as raised:
        _ = [item async for item in adapter.search(search_request())]

    assert raised.value.code == "TIMEOUT"
    assert "timed out after 17s" in str(raised.value)


@pytest.mark.asyncio
async def test_google_extracts_ping_and_resolves_200_goto_via_proxy(monkeypatch) -> None:
    seen_requests: list = []

    class SerpFetcher(ContentFetcher):
        backend_name = "scrapling_chrome"

        async def fetch(self, request):
            seen_requests.append(request)
            ping_url = (
                "/url?sa=t&amp;url="
                "https%3A%2F%2Fdocs.python.org%2F3%2Flibrary%2Fasyncio.html&amp;ved=1"
            )
            return FetchedDocument(
                url=request.url,
                final_url=request.url,
                mode=request.mode,
                status_code=200,
                markdown="",
                raw_html=f"""
                <html><body>
                  <a href="/goto?id=one" ping="{ping_url}">
                    <h3>Python asyncio docs</h3>
                  </a>
                  <a href="/goto?id=two">
                    <h3>PEP 492 coroutines</h3>
                  </a>
                </body></html>
                """,
                metadata={"engine": "fake_scrapling"},
            )

    goto_calls: list[dict] = []

    async def goto_handler(request: httpx.Request) -> httpx.Response:
        redirect = (
            '<html><head><meta http-equiv="refresh" '
            'content="0;url=https://peps.python.org/pep-0492/"></head></html>'
        )
        return httpx.Response(200, text=redirect, request=request)

    original_client = httpx.AsyncClient

    def make_client(*args, **kwargs):
        goto_calls.append(kwargs)
        cleaned = {k: v for k, v in kwargs.items() if k != "proxy"}
        return original_client(*args, **cleaned, transport=httpx.MockTransport(goto_handler))

    monkeypatch.setattr(
        "omnisearch.providers.browser.google.httpx.AsyncClient",
        make_client,
    )
    adapter = GoogleBrowserAdapter(
        chrome_fetcher=FakeFetcher(""),
        browser_fallback_fetchers=(SerpFetcher(),),
        ego_fetcher=FakeFetcher(""),
        chrome_user_data_dir="C:/dedicated",
        proxy_url_resolver=lambda: "http://127.0.0.1:17897",
    )

    results = [item async for item in adapter.search(search_request())]

    assert [str(item.url) for item in results] == [
        "https://docs.python.org/3/library/asyncio.html",
        "https://peps.python.org/pep-0492/",
    ]
    assert seen_requests[0].disable_resources is True
    assert len(goto_calls) == 1
    assert goto_calls[0]["proxy"] == "http://127.0.0.1:17897"
    assert goto_calls[0]["follow_redirects"] is False


@pytest.mark.asyncio
async def test_duckduckgo_handles_202_challenge_and_rotates_on_transport_error() -> None:
    rotations: list[str] = []

    class Challenge202ThenTransportThenOk(ContentFetcher):
        backend_name = "scrapling_chrome"
        calls = 0

        async def fetch(self, request):
            self.calls += 1
            if self.calls == 1:
                return FetchedDocument(
                    url=request.url,
                    final_url="https://lite.duckduckgo.com/lite/?q=test",
                    mode=request.mode,
                    status_code=202,
                    markdown="",
                    raw_html="<html><body>Accepted</body></html>",
                    metadata={"engine": "fake_scrapling"},
                )
            if self.calls == 2:
                raise RuntimeError("curl: (35) TLS connect error")
            return FetchedDocument(
                url=request.url,
                final_url=request.url,
                mode=request.mode,
                status_code=200,
                markdown="",
                raw_html=(
                    '<a data-testid="result-title-a" '
                    'href="https://example.org/ddg">DDG Hit</a>'
                ),
                metadata={"engine": "fake_scrapling"},
            )

    adapter = DuckDuckGoBrowserAdapter(
        chrome_fetcher=FakeFetcher(""),
        browser_fallback_fetchers=(Challenge202ThenTransportThenOk(),),
        ego_fetcher=FakeFetcher(""),
        chrome_user_data_dir="C:/dedicated",
        route_rotator=lambda reason: rotations.append(reason) or "next-node",
    )

    results = [item async for item in adapter.search(search_request())]

    assert [str(item.url) for item in results] == ["https://example.org/ddg"]
    assert rotations == ["duckduckgo:access_denied", "duckduckgo:transport_error"]


@pytest.mark.asyncio
async def test_google_extracts_snippets_and_role_heading_cards() -> None:
    html_doc = """
    <html><body>
      <div class="MjjYud">
        <a href="https://docs.python.org/3/library/asyncio.html">
          <h3>asyncio — Asynchronous I/O</h3>
        </a>
        <div class="VwiC3b">Official Python documentation for asyncio coroutines and tasks.</div>
      </div>
      <div data-hveid="CARD2">
        <a data-ved="xyz" href="https://peps.python.org/pep-0492/">
          <span role="heading">PEP 492 – Coroutines</span>
        </a>
        <div data-sncf="1">Coroutines with async and await syntax specification.</div>
      </div>
    </body></html>
    """
    fetcher = FakeFetcher(html_doc)
    fetcher.backend_name = "scrapling_chrome"
    adapter = GoogleBrowserAdapter(
        chrome_fetcher=FakeFetcher(""),
        browser_fallback_fetchers=(fetcher,),
        ego_fetcher=FakeFetcher(""),
        chrome_user_data_dir="C:/dedicated",
    )

    results = [item async for item in adapter.search(search_request())]

    assert [str(item.url) for item in results] == [
        "https://docs.python.org/3/library/asyncio.html",
        "https://peps.python.org/pep-0492/",
    ]
    assert results[0].snippet == "Official Python documentation for asyncio coroutines and tasks."
    assert results[1].title == "PEP 492 – Coroutines"
    assert results[1].snippet == "Coroutines with async and await syntax specification."


def test_other_browser_adapters_enable_resource_blocking_and_proxy() -> None:
    for adapter_cls in (
        BraveBrowserAdapter,
        RedditBrowserAdapter,
        YouTubeBrowserAdapter,
        XBrowserAdapter,
        GooglePatentsBrowserAdapter,
    ):
        assert adapter_cls.disable_resources is True
        assert adapter_cls.managed_browser_proxy_ref == "omnisearch://sticky-proxy"
    assert GoogleScholarBrowserAdapter.disable_resources is True


@pytest.mark.asyncio
async def test_google_extracts_live_n54pnb_sibling_snippet_when_snhf_present() -> None:
    html_doc = """
    <html><body>
      <div class="wHYlTd Ww4FFb tF2Cxc" data-hveid="CB4QAA">
        <div class="N54PNb BToiNc" data-snc="NcIebc">
          <div class="kb0PBd A9Y9g" data-snf="x5WNvb" data-snhf="0">
            <div class="yuRUbf">
              <div class="b8lM7">
                <span class="V9tjod">
                  <a href="https://docs.python.org/3/library/asyncio.html">
                    <h3>asyncio — Asynchronous I/O</h3>
                  </a>
                </span>
              </div>
            </div>
          </div>
          <div class="kb0PBd A9Y9g">
            asyncio is a library to write concurrent code using async/await syntax.
          </div>
        </div>
      </div>
    </body></html>
    """
    fetcher = FakeFetcher(html_doc)
    fetcher.backend_name = "scrapling_chrome"
    adapter = GoogleBrowserAdapter(
        chrome_fetcher=FakeFetcher(""),
        browser_fallback_fetchers=(fetcher,),
        ego_fetcher=FakeFetcher(""),
        chrome_user_data_dir="C:/dedicated",
    )

    results = [item async for item in adapter.search(search_request())]

    assert len(results) == 1
    assert (
        results[0].snippet
        == "asyncio is a library to write concurrent code using async/await syntax."
    )


@pytest.mark.asyncio
async def test_google_goto_follows_reordered_meta_refresh_bounce_and_shares_client(
    monkeypatch,
) -> None:
    class RegionalSerpFetcher(ContentFetcher):
        backend_name = "scrapling_chrome"

        async def fetch(self, request):
            return FetchedDocument(
                url=request.url,
                final_url="https://www.google.com.hk/search?q=test",
                mode=request.mode,
                status_code=200,
                markdown="",
                raw_html="""
                <html><body>
                  <a href="/goto?url=bounce1"><h3>First Bounce</h3></a>
                  <a href="/goto?url=direct2"><h3>Second Direct</h3></a>
                </body></html>
                """,
                metadata={"engine": "fake_scrapling"},
            )

    goto_calls: list[dict] = []
    seen_goto_urls: list[str] = []

    async def goto_handler(request: httpx.Request) -> httpx.Response:
        seen_goto_urls.append(str(request.url))
        url_str = str(request.url)
        if "url=bounce1" in url_str:
            html_bounce = (
                '<!doctype html><html><head>'
                '<meta content="0;url=/goto?url=hop2" http-equiv="refresh">'
                "</head></html>"
            )
            return httpx.Response(200, text=html_bounce, request=request)
        if "url=hop2" in url_str:
            return httpx.Response(
                302, headers={"Location": "https://example.org/one"}, request=request
            )
        if "url=direct2" in url_str:
            return httpx.Response(
                302, headers={"Location": "https://example.org/two"}, request=request
            )
        return httpx.Response(404, request=request)

    original_client = httpx.AsyncClient

    def make_client(*args, **kwargs):
        goto_calls.append(kwargs)
        cleaned = {k: v for k, v in kwargs.items() if k != "proxy"}
        return original_client(*args, **cleaned, transport=httpx.MockTransport(goto_handler))

    monkeypatch.setattr(
        "omnisearch.providers.browser.google.httpx.AsyncClient",
        make_client,
    )
    adapter = GoogleBrowserAdapter(
        chrome_fetcher=FakeFetcher(""),
        browser_fallback_fetchers=(RegionalSerpFetcher(),),
        ego_fetcher=FakeFetcher(""),
        chrome_user_data_dir="C:/dedicated",
        proxy_url_resolver=lambda: "http://127.0.0.1:17897",
    )

    results = [item async for item in adapter.search(search_request())]

    assert [str(item.url) for item in results] == [
        "https://example.org/one",
        "https://example.org/two",
    ]
    assert len(goto_calls) == 1
    assert all(url.startswith("https://www.google.com.hk/goto?") for url in seen_goto_urls)


@pytest.mark.asyncio
async def test_google_passes_load_dom_false_blocked_domains_and_caps_prepare(
    monkeypatch,
) -> None:
    seen_requests: list = []
    anchors = "".join(
        f'<a href="/goto?id={idx}"><h3>Result {idx}</h3></a>' for idx in range(10)
    )

    class SerpFetcher(ContentFetcher):
        backend_name = "scrapling_chrome"

        async def fetch(self, request):
            seen_requests.append(request)
            return FetchedDocument(
                url=request.url,
                final_url="https://www.google.com.hk/search?q=test",
                mode=request.mode,
                status_code=200,
                markdown="",
                raw_html=f"<html><body>{anchors}</body></html>",
                metadata={"engine": "fake_scrapling"},
            )

    goto_client_kwargs: list[dict] = []
    resolved_count = 0

    async def goto_handler(request: httpx.Request) -> httpx.Response:
        nonlocal resolved_count
        resolved_count += 1
        return httpx.Response(
            302, headers={"Location": f"https://example.org/{resolved_count}"}, request=request
        )

    original_client = httpx.AsyncClient

    def make_client(*args, **kwargs):
        goto_client_kwargs.append(kwargs)
        cleaned = {k: v for k, v in kwargs.items() if k != "proxy"}
        return original_client(*args, **cleaned, transport=httpx.MockTransport(goto_handler))

    monkeypatch.setattr("omnisearch.providers.browser.google.httpx.AsyncClient", make_client)
    adapter = GoogleBrowserAdapter(
        chrome_fetcher=FakeFetcher(""),
        browser_fallback_fetchers=(SerpFetcher(),),
        ego_fetcher=FakeFetcher(""),
        chrome_user_data_dir="C:/dedicated",
    )
    req = SearchRequest(query_id=uuid4(), query="audio watermark", max_results=3)

    results = [item async for item in adapter.search(req)]

    assert len(results) == 3
    assert seen_requests[0].load_dom is False
    assert "apis.google.com" in seen_requests[0].blocked_domains
    assert goto_client_kwargs[0]["timeout"] == 3.0
    assert resolved_count == 5


@pytest.mark.asyncio
async def test_google_browser_matches_search_host_to_active_proxy_region() -> None:
    current = ["[TAGMeta] 🇯🇵 日本 03丨1x JP"]
    seen_urls: list[str] = []

    class NamedFetcher(ContentFetcher):
        backend_name = "scrapling_chrome"

        async def fetch(self, request):
            seen_urls.append(str(request.url))
            if len(seen_urls) == 1:
                current[0] = "[TAGMeta] 🇺🇸 美国 01"
                raise TimeoutError("timed out")
            return FetchedDocument(
                url=request.url,
                final_url=request.url,
                mode=request.mode,
                status_code=200,
                markdown="Results",
                raw_html=(
                    "<html><body><div class='g'>"
                    "<a href='https://example.org/jp-ok'><h3>Result Title</h3></a>"
                    "<div class='VwiC3b'>Matched snippet</div></div></body></html>"
                ),
                metadata={"engine": "fake"},
            )

    adapter = GoogleBrowserAdapter(
        chrome_fetcher=NamedFetcher(),
        ego_fetcher=FakeFetcher(""),
        chrome_user_data_dir="C:/dedicated",
        route_identity=lambda: current[0],
    )
    req = SearchRequest(query_id=uuid4(), query="mechanical keyboard", max_results=3)

    results = [item async for item in adapter.search(req)]

    assert [str(item.url) for item in results] == ["https://example.org/jp-ok"]
    assert seen_urls[0].startswith("https://www.google.co.jp/search?")
    assert seen_urls[1].startswith("https://www.google.com/search?")
    assert seen_urls[0] != seen_urls[1]


def test_ego_fallback_disabled_omits_ego_from_all_browser_adapters() -> None:
    chrome = FakeFetcher("")
    ego = FakeFetcher("")
    adapters = [
        GoogleBrowserAdapter(
            chrome_fetcher=chrome,
            ego_fetcher=ego,
            chrome_user_data_dir="C:/dedicated",
            ego_fallback_enabled=False,
        ),
        DuckDuckGoBrowserAdapter(
            chrome_fetcher=chrome,
            ego_fetcher=ego,
            chrome_user_data_dir="C:/dedicated",
            ego_fallback_enabled=False,
        ),
        BraveBrowserAdapter(
            chrome_fetcher=chrome,
            ego_fetcher=ego,
            chrome_user_data_dir="C:/dedicated",
            ego_fallback_enabled=False,
        ),
        GoogleScholarBrowserAdapter(
            chrome_fetcher=chrome,
            ego_fetcher=ego,
            chrome_user_data_dir="C:/dedicated",
            ego_fallback_enabled=False,
        ),
        GooglePatentsBrowserAdapter(
            chrome_fetcher=chrome,
            ego_fetcher=ego,
            chrome_user_data_dir="C:/dedicated",
            ego_fallback_enabled=False,
        ),
        RedditBrowserAdapter(
            chrome_fetcher=chrome,
            ego_fetcher=ego,
            chrome_user_data_dir="C:/dedicated",
            ego_fallback_enabled=False,
        ),
        YouTubeBrowserAdapter(
            chrome_fetcher=chrome,
            ego_fetcher=ego,
            chrome_user_data_dir="C:/dedicated",
            ego_fallback_enabled=False,
        ),
        XBrowserAdapter(
            chrome_fetcher=chrome,
            ego_fetcher=ego,
            chrome_user_data_dir="C:/dedicated",
            ego_fallback_enabled=False,
        ),
    ]
    req = search_request()
    for adapter in adapters:
        assert "ego_browser" not in adapter.capabilities.backend
        assert all(
            fetcher is not ego and mode.value != "ego_browser"
            for _, fetcher, mode in adapter._attempts(req)
        )
