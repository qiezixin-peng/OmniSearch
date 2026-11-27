import asyncio
import json
from collections.abc import AsyncIterator
from urllib.parse import quote_plus

from lxml import html

from omnisearch.domain.enums import SourceCategory
from omnisearch.domain.models import SearchRequest, SearchResult
from omnisearch.fetchers import ContentFetcher, FetchMode
from omnisearch.providers.base import ProviderAdapter, ProviderError
from omnisearch.providers.browser.base import BrowserSearchAdapter


class GoogleScholarBrowserAdapter(BrowserSearchAdapter):
    source_id = "google_scholar"
    adapter_id = "google_scholar_chrome"
    category = SourceCategory.ACADEMIC
    result_type = "paper"
    search_capabilities = {"paper", "author", "citation"}
    # Official Scholar probes have their own 30-minute challenge cooldown.
    # Keep the adapter-level interval short so live Crossref recovery is not
    # forced to sleep for a full minute between independent queries.
    min_interval_seconds = 1.0
    access_denied_cooldown_seconds = 21_600.0
    prefer_ego_before_camoufox = True
    preferred_backends = (
        "ego_browser",
        "patchright_chrome",
        "scrapling_chrome",
        "camoufox",
    )
    managed_browser_proxy_ref = "omnisearch://sticky-proxy"
    solve_cloudflare = False
    disable_resources = True
    wait_selector = ".gs_ri, #gs_res_ccl_mid"
    wait_after_load_ms = 500
    stop_on_access_denied = False
    max_attempts = 2
    max_concurrency = 1
    official_probe_cooldown_seconds = 1_800.0

    def __init__(
        self,
        *,
        index_fallback: ProviderAdapter | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.index_fallback = index_fallback
        self._official_retry_after = 0.0

    async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
        now = asyncio.get_running_loop().time()
        failure = ProviderError(
            "ACCESS_DENIED",
            "official Google Scholar probe is cooling down after an access challenge",
            retryable=True,
        )
        if now >= self._official_retry_after:
            try:
                async for item in super().search(request):
                    yield item
                return
            except ProviderError as scholar_error:
                if self.index_fallback is None:
                    raise
                failure = scholar_error
                self._official_retry_after = now + self.official_probe_cooldown_seconds
        elif self.index_fallback is None:
            raise failure
        found = False
        async for item in self.index_fallback.search(request):
            found = True
            yield item.model_copy(
                update={
                    "source_id": self.source_id,
                    "adapter_id": "google_scholar_live_index",
                    "raw_payload": {
                        **item.raw_payload,
                        "fallback_used": True,
                        "fallback_path": f"{item.source_id}_live_academic_index",
                        "scholar_failure_code": failure.code,
                    },
                }
            )
        if not found:
            raise failure

    def _search_url(self, request: SearchRequest) -> str:
        language = (request.language or "en").split("-", 1)[0]
        return (
            f"https://scholar.google.com/scholar?q={quote_plus(request.query)}"
            f"&hl={language}&num=20"
        )

    def _parse(self, source: str) -> list[dict[str, str]]:
        tree = html.fromstring(source)
        records: list[dict[str, str]] = []
        for result in tree.cssselect(".gs_ri"):
            anchors = result.cssselect(".gs_rt a")
            if not anchors:
                continue
            anchor = anchors[0]
            title = " ".join(anchor.itertext()).strip()
            href = anchor.get("href", "")
            snippets = result.cssselect(".gs_rs")
            snippet = " ".join(snippets[0].itertext()).strip() if snippets else ""
            if title and href.startswith(("http://", "https://")):
                records.append({"title": title, "url": href, "snippet": snippet})
        return records


class GooglePatentsBrowserAdapter(BrowserSearchAdapter):
    source_id = "google_patents"
    adapter_id = "google_patents_chrome"
    category = SourceCategory.PATENT
    result_type = "patent"
    search_capabilities = {"patent", "inventor", "assignee", "citation"}
    prefer_ego_before_camoufox = True
    managed_browser_proxy_ref = "omnisearch://sticky-proxy"
    solve_cloudflare = False
    disable_resources = True
    wait_selector = "search-result-item, state-modifier[data-result]"
    wait_after_load_ms = 800
    attempt_timeout_ms = 12_000
    max_attempts = 3

    def _attempts(self, request: SearchRequest) -> list[tuple[str, ContentFetcher, FetchMode]]:
        attempts: list[tuple[str, ContentFetcher, FetchMode]] = []
        scrapling = next(
            (
                fetcher
                for fetcher in self.browser_fetchers
                if getattr(fetcher, "backend_name", "") == "scrapling_chrome"
            ),
            None,
        )
        if scrapling is not None:
            attempts.append((self._xhr_url(request), scrapling, FetchMode.HTTP))
        attempts.extend(super()._attempts(request))
        return attempts[: self.max_attempts]

    def _search_url(self, request: SearchRequest) -> str:
        return (
            f"https://patents.google.com/?q=({quote_plus(request.query)})"
            f"&oq={quote_plus(request.query)}"
        )

    @staticmethod
    def _xhr_url(request: SearchRequest) -> str:
        encoded_query = quote_plus(f"q={request.query}")
        return f"https://patents.google.com/xhr/query?url={encoded_query}&exp="

    def _parse(self, source: str) -> list[dict[str, str]]:
        json_source = source.lstrip()
        if not json_source.startswith("{") and "application/json" not in json_source[:200]:
            try:
                extracted = html.fromstring(source).text_content().strip()
            except (TypeError, ValueError):
                extracted = ""
            if extracted.startswith("{"):
                json_source = extracted
        if json_source.startswith("{"):
            try:
                payload = json.loads(json_source)
            except json.JSONDecodeError:
                payload = {}
            records: list[dict[str, str]] = []
            for cluster in (payload.get("results") or {}).get("cluster", []):
                for result in cluster.get("result", []):
                    data_result = result.get("id", "")
                    patent = result.get("patent") or {}
                    if not data_result.startswith("patent/"):
                        continue
                    patent_id = data_result.split("/", 2)[1]
                    title = self._fragment_text(patent.get("title", ""))
                    if not title:
                        continue
                    records.append(
                        {
                            "title": title,
                            "url": f"https://patents.google.com/{data_result}",
                            "snippet": self._fragment_text(patent.get("snippet", "")),
                            "external_id_name": "patent",
                            "external_id": patent_id,
                        }
                    )
            return records
        tree = html.fromstring(source)
        records = []
        for item in tree.cssselect("search-result-item"):
            state = item.cssselect("state-modifier[data-result]")
            titles = item.cssselect("h3")
            if not state or not titles:
                continue
            data_result = state[0].get("data-result", "")
            if not data_result.startswith("patent/"):
                continue
            patent_id = data_result.split("/", 2)[1]
            raw_nodes = item.cssselect("div.abstract raw-html")
            snippet = " ".join(raw_nodes[-1].itertext()).strip() if raw_nodes else ""
            records.append(
                {
                    "title": " ".join(titles[0].itertext()).strip(),
                    "url": f"https://patents.google.com/{data_result}",
                    "snippet": snippet,
                    "external_id_name": "patent",
                    "external_id": patent_id,
                }
            )
        return records

    @staticmethod
    def _fragment_text(value: str) -> str:
        if not value:
            return ""
        return " ".join(html.fromstring(f"<div>{value}</div>").text_content().split())
