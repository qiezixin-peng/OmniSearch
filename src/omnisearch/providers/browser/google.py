import asyncio
import re
from html import unescape as html_unescape
from typing import Any
from urllib.parse import parse_qs, quote_plus, urljoin, urlparse

import httpx
from lxml import html

from omnisearch.domain.models import SearchRequest
from omnisearch.fetchers import ContentFetcher, FetchMode
from omnisearch.network.sticky_proxy_config import classify_route_region
from omnisearch.providers.browser.base import BrowserSearchAdapter

_REGIONAL_GOOGLE_HOSTS: dict[str, tuple[str, ...]] = {
    "jp": ("www.google.co.jp", "www.google.com", "www.google.com.hk"),
    "kr": ("www.google.co.jp", "www.google.com", "www.google.com.hk"),
    "hk": ("www.google.com.hk", "www.google.co.jp", "www.google.com"),
    "tw": ("www.google.com.tw", "www.google.co.jp", "www.google.com"),
    "sg": ("www.google.com.sg", "www.google.com", "www.google.co.jp"),
    "us": ("www.google.com", "www.google.co.jp", "www.google.com.hk"),
    "eu": ("www.google.com", "www.google.co.jp", "www.google.com.hk"),
}


class GoogleBrowserAdapter(BrowserSearchAdapter):
    source_id = "google"
    adapter_id = "google_chrome"
    # Bind Google sessions cleanly per sticky proxy egress without switching
    # backends when one regional frontend returns an access challenge.
    access_denied_cooldown_seconds = 21_600.0
    preferred_backends = ("scrapling_chrome", "patchright_chrome", "ego_browser", "camoufox")
    managed_browser_proxy_ref = "omnisearch://sticky-proxy"
    solve_cloudflare = False
    disable_resources = True
    load_dom = False
    blocked_domains = (
        "apis.google.com", "ogs.google.com", "play.google.com",
        "googleadservices.com", "googletagmanager.com", "doubleclick.net",
    )
    wait_selector = "a h3, #search, #rso"
    wait_after_load_ms = 300
    max_attempts = 2
    # Scrapling's first browser startup can take longer than Patchright. Two
    # 14-second regional attempts, including cancellation allowances, fit just
    # inside the 35s source budget and avoid a false cold-start fallback.
    attempt_timeout_ms = 14_000

    def _attempts(self, request: SearchRequest) -> list[tuple[str, ContentFetcher, FetchMode]]:
        stealth = next(
            (
                fetcher
                for fetcher in self.browser_fetchers
                if getattr(fetcher, "backend_name", "") == "scrapling_chrome"
            ),
            None,
        )
        if stealth is not None:
            primary = self._search_url_for_host(request, "www.google.com.hk")
            alternate = self._search_url_for_host(request, "www.google.co.jp")
            # Standard Chromium is challenged on the available proxy pool,
            # while Scrapling's real stealth browser succeeds on the same
            # egress. Regional frontends also avoid repeatedly striking one
            # already restricted endpoint. Each challenge rotates the sticky
            # route before the next attempt.
            return [
                (primary, stealth, FetchMode.CHROME_MANAGED),
                (alternate, stealth, FetchMode.CHROME_MANAGED),
            ]
        primary, text_only = self._search_urls(request)
        relaxed = self._relaxed_search_url(request)
        if relaxed != primary:
            return [
                (primary, self.ego_fetcher, FetchMode.EGO_BROWSER),
                (primary, self.chrome_fetcher, FetchMode.CHROME_MANAGED),
                (relaxed, self.chrome_fetcher, FetchMode.CHROME_MANAGED),
            ]
        return [
            (primary, self.ego_fetcher, FetchMode.EGO_BROWSER),
            (primary, self.chrome_fetcher, FetchMode.CHROME_MANAGED),
            (text_only, self.chrome_fetcher, FetchMode.CHROME_MANAGED),
        ]

    def _resolve_attempt_url(
        self,
        url: str,
        request: SearchRequest,
        *,
        mode: FetchMode,
        route: str | None,
        used_urls: set[str],
    ) -> str:
        if mode is not FetchMode.CHROME_MANAGED or not route or "udm=14" in url:
            return url
        standard = {
            self._search_url_for_host(request, h)
            for h in ("www.google.com", "www.google.com.hk", "www.google.co.jp")
        }
        if url not in standard:
            return url
        hosts = _REGIONAL_GOOGLE_HOSTS.get(classify_route_region(route))
        if not hosts:
            return url
        for host in hosts:
            candidate = self._search_url_for_host(request, host)
            if candidate not in used_urls:
                return candidate
        return url

    def _search_url(self, request: SearchRequest) -> str:
        return self._search_url_for_host(request, "www.google.com")

    @staticmethod
    def _search_url_for_host(request: SearchRequest, host: str) -> str:
        query = request.query + (f" site:{request.domain}" if request.domain else "")
        language = (request.language or "en").split("-", 1)[0]
        return f"https://{host}/search?q={quote_plus(query)}&hl={language}&num=10"

    def _search_urls(self, request: SearchRequest) -> list[str]:
        primary = self._search_url(request)
        separator = "&" if "?" in primary else "?"
        return [primary, f"{primary}{separator}udm=14&filter=0"]

    def _relaxed_search_url(
        self, request: SearchRequest, *, host: str = "www.google.com"
    ) -> str:
        query = re.sub(r"(?i)(?:^|\s)site:\S+", " ", request.query)
        query = " ".join(query.split())
        if query == request.query and request.domain is None:
            return self._search_url_for_host(request, host)
        language = (request.language or "en").split("-", 1)[0]
        return f"https://{host}/search?q={quote_plus(query)}&hl={language}&num=10"

    def _parse(self, source: str) -> list[dict[str, str]]:
        tree = html.fromstring(source)
        records: list[dict[str, str]] = []
        seen_anchors: set[int] = set()
        anchors = list(tree.xpath("//a[.//h3]"))
        anchors.extend(tree.xpath('//a[@data-ved and .//*[@role="heading"]]'))
        for anchor in anchors:
            anchor_id = id(anchor)
            if anchor_id in seen_anchors:
                continue
            seen_anchors.add(anchor_id)
            href = anchor.get("href", "")
            if href.startswith("/url?"):
                query_params = parse_qs(urlparse(href).query)
                href = (query_params.get("q") or query_params.get("url") or [""])[0]
            if href.startswith("/goto?"):
                ping_target = self._extract_google_ping_target(anchor.get("ping", ""))
                if ping_target is not None:
                    href = ping_target
            parsed = urlparse(href)
            is_google_redirect = href.startswith("/goto?")
            if not is_google_redirect and (
                parsed.scheme not in {"http", "https"}
                or self._is_google_search_host(parsed.hostname)
            ):
                continue
            title_parts = anchor.xpath(".//h3//text()") or anchor.xpath(
                './/*[@role="heading"]//text()'
            )
            title = " ".join(title_parts).strip()
            if not title:
                continue
            record: dict[str, str] = {"title": title, "url": href}
            snippet = self._extract_snippet(anchor, title)
            if snippet:
                record["snippet"] = snippet
            records.append(record)
        return records

    @staticmethod
    def _extract_snippet(anchor: Any, title: str) -> str:
        node = anchor
        for _ in range(7):
            prev_child = node
            parent = node.getparent()
            if parent is None:
                break
            node = parent
            classes = set((node.get("class") or "").split())
            is_card = (
                bool(classes & {"g", "MjjYud", "tF2Cxc", "N54PNb", "kvH3mc"})
                or node.get("data-snc") is not None
                or node.get("data-hveid") is not None
            )
            snippet_nodes = node.cssselect(
                'div.VwiC3b, span.aCOpRe, [data-sncf], [data-content-feature="1"], '
                '.MUxGbd.yDYNvb, div[style*="-webkit-line-clamp"]'
            )
            for snippet_node in snippet_nodes:
                text = " ".join(snippet_node.itertext()).strip()
                if text and text != title:
                    return text
            if is_card:
                for child in node:
                    if child is prev_child or child.tag != "div":
                        continue
                    if child.xpath(".//h3") or child.xpath('.//*[@role="heading"]'):
                        continue
                    text = " ".join(child.itertext()).strip()
                    if text and text != title:
                        return text
                break
        return ""

    @classmethod
    def _extract_google_ping_target(cls, ping: str) -> str | None:
        if not ping:
            return None
        for token in ping.split():
            query_params = parse_qs(urlparse(token).query)
            for key in ("url", "q"):
                for candidate in query_params.get(key, ()):
                    parsed = urlparse(candidate)
                    if parsed.scheme in {"http", "https"} and not cls._is_google_search_host(
                        parsed.hostname
                    ):
                        return candidate
        return None

    @classmethod
    def _unwrap_google_url(cls, candidate: str) -> str:
        parsed = urlparse(candidate)
        if parsed.path == "/url" and parsed.query:
            query_params = parse_qs(parsed.query)
            unwrapped = (query_params.get("q") or query_params.get("url") or [""])[0]
            if unwrapped:
                return unwrapped
        return candidate

    @classmethod
    def _extract_redirect_step_from_html(
        cls, body: str, base_url: str, *, allow_internal_hop: bool = True
    ) -> tuple[str | None, float]:
        text = html_unescape(body or "")
        redirect_candidates: list[tuple[str, float]] = []
        anchor_candidates: list[str] = []
        fragment = None
        try:
            fragment = html.fromstring(body)
        except Exception:
            fragment = None
        if fragment is not None:
            for meta in fragment.xpath("//meta[@content]"):
                if (meta.get("http-equiv") or "").strip().casefold() != "refresh":
                    continue
                content = (meta.get("content") or "").strip()
                delay_match = re.match(r"^\s*(\d+(?:\.\d+)?)\s*;", content)
                delay = float(delay_match.group(1)) if delay_match else 0.0
                url_match = re.search(
                    r"url\s*=\s*['\"]?([^'\"\s;>]+)", content, flags=re.IGNORECASE
                )
                if url_match:
                    redirect_candidates.append(
                        (urljoin(base_url, html_unescape(url_match.group(1))), delay)
                    )
            for anchor in fragment.xpath("//a[@href]"):
                href = anchor.get("href", "").strip()
                if href:
                    anchor_candidates.append(urljoin(base_url, href))
        js_patterns = (
            r'<meta[^>]+http-equiv=["\']?refresh["\']?[^>]+content=["\'][^"\']*url=([^"\'\s>]+)',
            r'(?:window\.location(?:\.href)?|location\.href)\s*=\s*["\']([^"\']+)["\']',
            r'location\.replace\(\s*["\']([^"\']+)["\']\s*\)',
            r'["\']redirectUrl["\']\s*:\s*["\']([^"\']+)["\']',
        )
        for pattern in js_patterns:
            for match in re.findall(pattern, text, flags=re.IGNORECASE):
                cleaned = match.replace("\\/", "/").replace("\\u0026", "&").replace("\\x26", "&")
                redirect_candidates.append((urljoin(base_url, cleaned), 0.0))
        combined = [*redirect_candidates, *((cand, 0.0) for cand in anchor_candidates)]
        for raw_candidate, _delay in combined:
            candidate = cls._unwrap_google_url(raw_candidate)
            parsed = urlparse(candidate)
            if parsed.scheme in {"http", "https"} and not cls._is_google_search_host(
                parsed.hostname
            ):
                return candidate, 0.0
        if allow_internal_hop:
            for raw_candidate, delay in redirect_candidates:
                parsed = urlparse(raw_candidate)
                if (
                    parsed.scheme in {"http", "https"}
                    and cls._is_google_search_host(parsed.hostname)
                    and parsed.path.startswith(("/goto", "/url"))
                    and raw_candidate != base_url
                ):
                    return raw_candidate, min(max(delay, 0.0), 4.0)
        return None, 0.0

    @classmethod
    def _extract_redirect_url_from_html(cls, body: str, base_url: str) -> str | None:
        target, _delay = cls._extract_redirect_step_from_html(
            body, base_url, allow_internal_hop=False
        )
        return target

    async def _prepare_candidates(
        self,
        candidates: list[dict[str, str]],
        limit: int,
        *,
        base_url: str = "",
    ) -> list[dict[str, str]]:
        batch = candidates[:limit]
        if not any(item["url"].startswith("/goto?") for item in batch):
            return batch
        resolved_base = base_url or "https://www.google.com"
        proxy_url: str | None = None
        if self.proxy_url_resolver is not None:
            try:
                proxy_url = await asyncio.to_thread(self.proxy_url_resolver)
            except Exception:
                proxy_url = None
        semaphore = asyncio.Semaphore(6)
        results: list[dict[str, str] | None] = [None] * len(batch)

        async def resolve_at(
            index: int, item: dict[str, str], client: httpx.AsyncClient
        ) -> None:
            if not item["url"].startswith("/goto?"):
                results[index] = item
                return
            async with semaphore:
                try:
                    async with asyncio.timeout(6.0):
                        results[index] = await self._prepare_item(
                            item, client=client, base_url=resolved_base
                        )
                except (TimeoutError, httpx.HTTPError):
                    results[index] = None

        async with httpx.AsyncClient(
            proxy=proxy_url,
            follow_redirects=False,
            trust_env=False,
            timeout=3.0,
        ) as client:
            try:
                async with asyncio.timeout(8.0):
                    await asyncio.gather(
                        *(resolve_at(idx, item, client) for idx, item in enumerate(batch))
                    )
            except TimeoutError:
                pass
        return [item for item in results if item is not None]

    async def _resolve_goto_hops(
        self,
        item: dict[str, str],
        client: httpx.AsyncClient,
        base_url: str,
    ) -> dict[str, str] | None:
        current_url = urljoin(base_url, item["url"])
        for hop in range(4):
            response = await client.get(current_url)
            delay = 0.0
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                if not location:
                    return None
                next_url = urljoin(current_url, location)
            elif response.status_code == 200:
                extracted, delay = self._extract_redirect_step_from_html(
                    response.text, current_url
                )
                if extracted is None:
                    return None
                next_url = extracted
            else:
                return None
            next_url = self._unwrap_google_url(next_url)
            parsed_next = urlparse(next_url)
            if parsed_next.scheme not in {"http", "https"}:
                return None
            if not self._is_google_search_host(parsed_next.hostname):
                return {**item, "url": next_url}
            if hop < 3 and delay > 0:
                await asyncio.sleep(delay)
            current_url = next_url
        return None

    async def _prepare_item(
        self,
        item: dict[str, str],
        *,
        client: httpx.AsyncClient | None = None,
        base_url: str = "https://www.google.com",
    ) -> dict[str, str] | None:
        href = item["url"]
        if not href.startswith("/goto?"):
            return item
        if client is not None:
            try:
                return await self._resolve_goto_hops(item, client, base_url)
            except httpx.HTTPError:
                return None
        proxy_url: str | None = None
        if self.proxy_url_resolver is not None:
            try:
                proxy_url = await asyncio.to_thread(self.proxy_url_resolver)
            except Exception:
                proxy_url = None
        try:
            async with httpx.AsyncClient(
                proxy=proxy_url,
                follow_redirects=False,
                trust_env=False,
                timeout=5.0,
            ) as owned_client:
                return await self._resolve_goto_hops(item, owned_client, base_url)
        except httpx.HTTPError:
            return None

    @staticmethod
    def _is_google_search_host(hostname: str | None) -> bool:
        """Reject Google search navigation without dropping Google-owned sources."""
        host = (hostname or "").lower().rstrip(".")
        return host == "google.com" or host.startswith("www.google.")

    def _is_empty_results_page(self, document, request: SearchRequest) -> bool:
        source = (document.raw_html or "").casefold()
        final_url = str(document.final_url).casefold()
        has_google_chrome = (
            "google." in final_url
            or 'id="topstuff"' in source
            or 'id="search"' in source
            or 'name="q"' in source
        )
        if not has_google_chrome:
            return False
        markers = (
            "did not match any documents",
            "no results found for",
            "找不到和您的查询",
            "找不到符合您查询条件",
            "找不到与",
            "没有找到与",
            "找不到符合您搜尋字詞",
            "に一致する情報は見つかりませんでした",
            "no se han encontrado resultados",
            "aucun document ne correspond",
            "es wurden keine mit ihrer suchanfrage",
        )
        return any(marker in source for marker in markers)
