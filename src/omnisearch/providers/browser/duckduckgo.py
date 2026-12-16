import re
from urllib.parse import parse_qs, quote_plus, urlparse

from lxml import html

from omnisearch.domain.models import SearchRequest
from omnisearch.fetchers import ContentFetcher, FetchMode
from omnisearch.providers.browser.base import BrowserSearchAdapter


class DuckDuckGoBrowserAdapter(BrowserSearchAdapter):
    source_id = "duckduckgo"
    adapter_id = "duckduckgo_chrome"
    preferred_backends = (
        "scrapling_chrome",
        "patchright_chrome",
        "ego_browser",
        "camoufox",
    )
    max_attempts = 3
    # DuckDuckGo aggressively challenges bursts even when each request is
    # serialized. Space query starts so a multilingual research batch does
    # not turn into a self-inflicted temporary ban.
    min_interval_seconds = 5.0
    attempt_timeout_ms = 10_000
    wait_after_load_ms = 800
    wait_selector = '[data-testid="result-title-a"], a.result__a'
    disable_resources = True
    managed_browser_proxy_ref = "omnisearch://sticky-proxy"
    managed_browser_bypass_system_proxy = False
    solve_cloudflare = False

    def _search_url(self, request: SearchRequest) -> str:
        query = request.query + (f" site:{request.domain}" if request.domain else "")
        return f"https://lite.duckduckgo.com/lite/?q={quote_plus(query)}"

    def _search_urls(self, request: SearchRequest) -> list[str]:
        query = request.query + (f" site:{request.domain}" if request.domain else "")
        encoded = quote_plus(query)
        return [
            f"https://lite.duckduckgo.com/lite/?q={encoded}",
            f"https://duckduckgo.com/?q={encoded}&ia=web",
        ]

    def _attempts(self, request: SearchRequest) -> list[tuple[str, ContentFetcher, FetchMode]]:
        html_url, dynamic_url = self._search_urls(request)
        relaxed_url = self._relaxed_search_url(request)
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
            # The official Lite endpoint normally completes in about one second.
            # On a challenge, BrowserSearchAdapter rotates the sticky route. When
            # scoped queries relaxed site:, try the exact Lite endpoint next,
            # then fall back to Scrapling's stealthy browser on the dynamic page.
            if relaxed_url != html_url:
                attempts.extend(
                    [
                        (relaxed_url, scrapling, FetchMode.HTTP),
                        (html_url, scrapling, FetchMode.HTTP),
                        (dynamic_url, scrapling, FetchMode.CHROME_MANAGED),
                    ]
                )
            else:
                attempts.extend(
                    [
                        (html_url, scrapling, FetchMode.HTTP),
                        (dynamic_url, scrapling, FetchMode.CHROME_MANAGED),
                        (dynamic_url, scrapling, FetchMode.CHROME_MANAGED),
                    ]
                )
        else:
            attempts.extend(
                [
                    (dynamic_url, self.ego_fetcher, FetchMode.EGO_BROWSER),
                    (dynamic_url, self.chrome_fetcher, FetchMode.CHROME_MANAGED),
                ]
            )
        if scrapling is None:
            fallback = next(
                (
                    fetcher
                    for fetcher in self.browser_fetchers
                    if fetcher is not self.chrome_fetcher
                ),
                None,
            )
            if fallback is not None:
                attempts.append((dynamic_url, fallback, FetchMode.CHROME_MANAGED))
        return attempts[: self.max_attempts]

    def _timeout_for_attempt(self, fetcher: ContentFetcher, mode: FetchMode) -> int:
        # Including the outer 3s cancellation/cleanup allowance, worst-case
        # outer budgets stay <= 29.5s (and <= 26s when relaxed HTTP tries twice).
        return 4_500 if mode is FetchMode.HTTP else 8_000

    def _relaxed_search_url(self, request: SearchRequest) -> str:
        query = request.query + (f" site:{request.domain}" if request.domain else "")
        scopes = re.findall(r"(?i)(?:^|\s)site:([^\s]+)", query)
        if not scopes:
            return self._search_url(request)
        query = re.sub(r"(?i)(?:^|\s)site:[^\s]+", " ", query)
        query = " ".join(query.split())
        scope_terms = " ".join(self._scope_terms(scope) for scope in scopes)
        return f"https://lite.duckduckgo.com/lite/?q={quote_plus(query + ' ' + scope_terms)}"

    @staticmethod
    def _scope_terms(scope: str) -> str:
        host, _, path = scope.casefold().removeprefix("www.").partition("/")
        labels = host.split(".")
        # Search by recognizable site name rather than the literal hostname.
        # DuckDuckGo commonly returns no results for "dribbble.com" while the
        # equivalent "dribbble shots" query has the expected indexed pages.
        host_terms = labels[:-1] if len(labels) > 1 else labels
        return " ".join([*host_terms, *path.split("/")]).strip()

    def _filter_candidates(
        self,
        candidates: list[dict[str, str]],
        request: SearchRequest,
        attempt_url: str,
    ) -> list[dict[str, str]]:
        if attempt_url != self._relaxed_search_url(request):
            return candidates
        query = request.query + (f" site:{request.domain}" if request.domain else "")
        scopes = re.findall(r"(?i)(?:^|\s)site:([^\s]+)", query)
        if not scopes:
            return candidates

        def matches_scope(candidate: dict[str, str]) -> bool:
            parsed = urlparse(candidate["url"])
            host = (parsed.hostname or "").casefold().removeprefix("www.")
            path = parsed.path.casefold().rstrip("/")
            for scope in scopes:
                normalized = scope.casefold().removeprefix("www.").rstrip("/")
                scope_host, _, scope_path = normalized.partition("/")
                if host != scope_host and not host.endswith("." + scope_host):
                    continue
                if not scope_path or path.startswith("/" + scope_path):
                    return True
            return False

        return [candidate for candidate in candidates if matches_scope(candidate)]

    def _parse(self, source: str) -> list[dict[str, str]]:
        tree = html.fromstring(source)
        records: list[dict[str, str]] = []
        anchors = tree.cssselect('[data-testid="result-title-a"], a.result__a, a.result-link')
        for anchor in anchors:
            href = anchor.get("href", "")
            if "uddg=" in href:
                href = parse_qs(urlparse(href).query).get("uddg", [href])[0]
            title = " ".join(anchor.itertext()).strip()
            container = anchor.getparent()
            while (
                container is not None
                and container.tag != "article"
                and "result" not in (container.get("class") or "")
            ):
                container = container.getparent()
            snippet = ""
            if container is not None:
                snippets = container.cssselect(
                    '.result__snippet, [data-result="snippet"], [data-testid="result-snippet"]'
                )
                if snippets:
                    snippet = " ".join(snippets[0].itertext()).strip()
            if title and href.startswith(("http://", "https://")):
                records.append({"title": title, "url": href, "snippet": snippet})
        return records

    def _is_empty_results_page(self, document, request: SearchRequest) -> bool:
        source = (document.raw_html or "").casefold()
        final_url = str(document.final_url).casefold()
        has_ddg_chrome = (
            "duckduckgo.com" in final_url
            or "duckduckgo" in source
            or 'class="results' in source
        )
        if not has_ddg_chrome:
            return False
        markers = (
            "no results.",
            "no results found",
            "no more results",
            "were not found",
            "未找到结果",
            "没有找到结果",
        )
        return any(marker in source for marker in markers)

    @staticmethod
    def _is_access_denied(document) -> bool:
        if document.status_code == 202:
            return True
        return BrowserSearchAdapter._is_access_denied(document)
