import asyncio
import hashlib
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from urllib.parse import urlparse

import httpx

from omnisearch.domain.enums import Channel, SourceCategory
from omnisearch.domain.models import ProviderCapabilities, SearchRequest, SearchResult
from omnisearch.fetchers import ContentFetcher, FetchMode, FetchRequest
from omnisearch.providers.base import ProviderAdapter, ProviderError


class BrowserSearchAdapter(ProviderAdapter):
    source_id: str
    adapter_id: str
    category = SourceCategory.WEB
    result_type = "web_page"
    search_capabilities = {"web"}
    attempt_timeout_ms = 15_000
    slow_backend_timeout_ms = 20_000
    max_attempts: int | None = 4
    # Every adapter uses one persistent profile per source. Concurrent launches
    # against the same directory corrupt the session and close each other's
    # browser contexts, so parallelism belongs across sources, not within one.
    max_concurrency = 1
    wait_after_load_ms = 1_200
    wait_selector: str | None = None
    disable_resources = False
    load_dom: bool = True
    blocked_domains: tuple[str, ...] = ()
    prefer_ego_before_camoufox = False
    preferred_backends: tuple[str, ...] = ()
    stop_on_access_denied = False
    solve_cloudflare = True
    managed_browser_bypass_system_proxy = False
    managed_browser_proxy_ref: str | None = None

    def __init__(
        self,
        *,
        chrome_fetcher: ContentFetcher,
        ego_fetcher: ContentFetcher | None,
        chrome_user_data_dir: str,
        browser_fallback_fetchers: tuple[ContentFetcher, ...] = (),
        ego_fallback_enabled: bool = True,
        route_rotator: Callable[[str], str | None] | None = None,
        route_identity: Callable[[], str | None] | None = None,
        route_lease: Callable[[], AbstractContextManager[None]] | None = None,
        proxy_url_resolver: Callable[[], str | None] | None = None,
    ) -> None:
        self.chrome_fetcher = chrome_fetcher
        self.browser_fetchers = (chrome_fetcher, *browser_fallback_fetchers)
        self.ego_fetcher = ego_fetcher
        self.ego_fallback_enabled = ego_fallback_enabled and ego_fetcher is not None
        self.chrome_user_data_dir = str(Path(chrome_user_data_dir) / self.source_id)
        self.route_rotator = route_rotator
        self.route_identity = route_identity
        self.route_lease = route_lease
        self.proxy_url_resolver = proxy_url_resolver

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            source_id=self.source_id,
            adapter_id=self.adapter_id,
            category=self.category,
            channel=Channel.BROWSER,
            supported_languages={"*"},
            search_capabilities=self.search_capabilities,
            supports_pagination=False,
            supports_date_filter=False,
            supports_domain_filter=True,
            max_concurrency=self.max_concurrency,
            backend="+".join(
                "ego_browser"
                if mode is FetchMode.EGO_BROWSER
                else getattr(fetcher, "backend_name", type(fetcher).__name__)
                for fetcher, mode in self._fetcher_sequence()
            ),
        )

    async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
        failures: list[str] = []
        access_denied = False
        confirmed_empty = False
        timeout_count = 0
        attempt_count = 0
        document = None
        parsed_items: list[dict[str, str]] = []
        used_urls: set[str] = set()
        attempts = list(self._attempts(request))
        for attempt_index, (url, fetcher, mode) in enumerate(attempts, start=1):
            attempt_count = attempt_index
            fetch_timeout_ms = self._timeout_for_attempt(fetcher, mode)
            uses_shared_proxy = (
                self.managed_browser_proxy_ref is not None
                and mode in {FetchMode.CHROME_MANAGED, FetchMode.HTTP}
            )
            lease_cm = (
                self.route_lease()
                if uses_shared_proxy and self.route_lease is not None
                else nullcontext()
            )
            profile_dir: str | None = None
            active_route: str | None = None
            try:
                if mode is FetchMode.CHROME_MANAGED:
                    async with asyncio.timeout(12):
                        profile_dir, active_route = await self._resolve_managed_profile()
                url = self._resolve_attempt_url(
                    url,
                    request,
                    mode=mode,
                    route=active_route,
                    used_urls=used_urls,
                )
                used_urls.add(url)
                with lease_cm:
                    async with asyncio.timeout((fetch_timeout_ms + 3_000) / 1_000):
                        document = await fetcher.fetch(
                            FetchRequest(
                                url=url,
                                mode=mode,
                                timeout_ms=fetch_timeout_ms,
                                chrome_user_data_dir=profile_dir,
                                ego_task_name=(f"OmniSearch {self.source_id} {request.query_id}"),
                                solve_cloudflare=self.solve_cloudflare,
                                # The adapter owns the fallback chain. Backend-level
                                # retries make one failed endpoint consume the whole
                                # source budget and prevent the next independent path.
                                retries=0,
                                retry_delay_ms=0,
                                network_idle=False,
                                wait_selector=self.wait_selector,
                                wait_after_load_ms=self.wait_after_load_ms,
                                disable_resources=self.disable_resources,
                                load_dom=self.load_dom,
                                blocked_domains=self.blocked_domains,
                                main_content_only=False,
                                bypass_system_proxy=(
                                    self.managed_browser_bypass_system_proxy
                                    and mode is FetchMode.CHROME_MANAGED
                                ),
                                proxy_secret_ref=(
                                    self.managed_browser_proxy_ref
                                    if uses_shared_proxy
                                    else None
                                ),
                            )
                        )
                if document.raw_html:
                    if self._is_access_denied(document):
                        access_denied = True
                        failures.append(f"{mode.value} {url}: access challenge or rate limit")
                        if mode is not FetchMode.EGO_BROWSER and self.route_rotator:
                            try:
                                await asyncio.to_thread(
                                    self.route_rotator,
                                    f"{self.source_id}:access_denied",
                                )
                            except Exception as error:
                                failures.append(f"proxy rotation failed: {error}")
                        if self.stop_on_access_denied:
                            break
                        continue
                    raw_candidates = self._parse(document.raw_html)
                    candidates = self._filter_candidates(raw_candidates, request, url)
                    parsed_items = await self._prepare_candidates(
                        candidates,
                        min(len(candidates), request.max_results + 2),
                        base_url=str(document.final_url or url),
                    )
                    if (
                        not parsed_items
                        and not raw_candidates
                        and document.status_code == 200
                        and self._is_empty_results_page(document, request)
                    ):
                        confirmed_empty = True
                        break
                if parsed_items:
                    break
                failures.append(f"{mode.value} {url}: no search results found in returned page")
            except Exception as error:
                if isinstance(error, TimeoutError):
                    timeout_count += 1
                    detail = (
                        str(error)
                        or f"timed out after {(fetch_timeout_ms + 3_000) / 1_000:g}s"
                    )
                else:
                    detail = str(error) or type(error).__name__
                failures.append(f"{mode.value} {url}: {detail}")
                if (
                    attempt_index < len(attempts)
                    and uses_shared_proxy
                    and self.route_rotator is not None
                    and self._is_transport_route_error(error)
                ):
                    try:
                        await asyncio.to_thread(
                            self.route_rotator,
                            f"{self.source_id}:transport_error",
                        )
                    except Exception as rotation_error:
                        failures.append(f"proxy rotation failed: {rotation_error}")
            if parsed_items:
                break
        if confirmed_empty and not parsed_items:
            return
        if document is None or not parsed_items:
            error_code = (
                "ACCESS_DENIED"
                if access_denied
                else "TIMEOUT"
                if timeout_count and timeout_count == attempt_count
                else "BROWSER_SEARCH_FAILED"
            )
            raise ProviderError(
                error_code,
                "; ".join(failures) or f"{self.source_id} returned no HTML",
                retryable=True,
            )
        seen: set[str] = set()
        for rank, item in enumerate(parsed_items, start=1):
            if item["url"] in seen:
                continue
            seen.add(item["url"])
            yield SearchResult(
                source_id=self.source_id,
                adapter_id=self.adapter_id,
                channel=Channel.BROWSER,
                result_type=self._result_type_for_url(item["url"]),
                title=item["title"],
                url=item["url"],
                original_language=request.language,
                snippet=item.get("snippet"),
                external_identifiers=(
                    {item["external_id_name"]: item["external_id"]}
                    if item.get("external_id_name") and item.get("external_id")
                    else {}
                ),
                raw_payload={
                    "rank": rank,
                    "browser_engine": document.metadata.get("engine"),
                    "fallback_used": bool(failures),
                    "failed_attempts": failures[:10],
                },
            )
            if rank >= request.max_results:
                break

    def _search_url(self, request: SearchRequest) -> str:
        raise NotImplementedError

    def _search_urls(self, request: SearchRequest) -> list[str]:
        return [self._search_url(request)]

    def _attempts(self, request: SearchRequest) -> list[tuple[str, ContentFetcher, FetchMode]]:
        urls = self._search_urls(request)
        fetchers = self._fetcher_sequence()
        # Diversify both the endpoint and browser backend early. URL-major
        # ordering used to spend the entire latency budget retrying one blocked
        # endpoint and never reached DuckDuckGo's dynamic page or an indexed
        # community fallback.
        attempts: list[tuple[str, ContentFetcher, FetchMode]] = []
        seen: set[tuple[int, int]] = set()
        for fetcher_index, (fetcher, mode) in enumerate(fetchers):
            url_index = fetcher_index % len(urls)
            attempts.append((urls[url_index], fetcher, mode))
            seen.add((url_index, fetcher_index))
        for url_index, url in enumerate(urls):
            for fetcher_index, (fetcher, mode) in enumerate(fetchers):
                if (url_index, fetcher_index) not in seen:
                    attempts.append((url, fetcher, mode))
        return attempts[: self.max_attempts] if self.max_attempts is not None else attempts

    def _ego_entries(self) -> list[tuple[ContentFetcher, FetchMode]]:
        if self.ego_fallback_enabled and self.ego_fetcher is not None:
            return [(self.ego_fetcher, FetchMode.EGO_BROWSER)]
        return []

    def _ego_attempt(self, url: str) -> list[tuple[str, ContentFetcher, FetchMode]]:
        return [(url, fetcher, mode) for fetcher, mode in self._ego_entries()]

    def _fetcher_sequence(self) -> list[tuple[ContentFetcher, FetchMode]]:
        ego = self._ego_entries()
        candidates = [*((f, FetchMode.CHROME_MANAGED) for f in self.browser_fetchers), *ego]
        if self.preferred_backends:
            priorities = {backend: index for index, backend in enumerate(self.preferred_backends)}
            return sorted(
                candidates,
                key=lambda item: priorities.get(self._backend_name(*item), len(priorities)),
            )
        if self.prefer_ego_before_camoufox:
            fast = [
                (f, FetchMode.CHROME_MANAGED)
                for f in self.browser_fetchers
                if getattr(f, "backend_name", "") != "camoufox"
            ]
            camoufox = [
                (f, FetchMode.CHROME_MANAGED)
                for f in self.browser_fetchers
                if getattr(f, "backend_name", "") == "camoufox"
            ]
            return [*fast, *ego, *camoufox]
        return candidates

    def _timeout_for_attempt(self, fetcher: ContentFetcher, mode: FetchMode) -> int:
        if getattr(fetcher, "backend_name", "") == "camoufox":
            return self.slow_backend_timeout_ms
        return self.attempt_timeout_ms

    def _resolve_attempt_url(
        self,
        url: str,
        request: SearchRequest,
        *,
        mode: FetchMode,
        route: str | None,
        used_urls: set[str],
    ) -> str:
        return url

    async def _resolve_managed_profile(self) -> tuple[str, str | None]:
        route = None
        if self.route_identity is not None:
            try:
                route = await asyncio.to_thread(self.route_identity)
            except Exception:
                route = None
        if not route:
            return str(Path(self.chrome_user_data_dir) / "default"), None
        route_key = hashlib.sha256(route.encode("utf-8")).hexdigest()[:16]
        return str(Path(self.chrome_user_data_dir) / route_key), route

    async def _managed_profile_dir(self) -> str:
        """Bind cookies and browser storage to the stable proxy egress."""
        profile_dir, _ = await self._resolve_managed_profile()
        return profile_dir

    @staticmethod
    def _backend_name(fetcher: ContentFetcher, mode: FetchMode) -> str:
        if mode is FetchMode.EGO_BROWSER:
            return "ego_browser"
        return str(getattr(fetcher, "backend_name", type(fetcher).__name__))

    def _parse(self, source: str) -> list[dict[str, str]]:
        raise NotImplementedError

    def _filter_candidates(
        self,
        candidates: list[dict[str, str]],
        request: SearchRequest,
        attempt_url: str,
    ) -> list[dict[str, str]]:
        return candidates

    def _result_type_for_url(self, url: str) -> str:
        parsed = urlparse(url)
        host = parsed.hostname or ""
        path_parts = [part for part in parsed.path.split("/") if part]
        if (
            host.removeprefix("www.") in {"github.com", "gitlab.com", "codeberg.org"}
            and len(path_parts) >= 2
        ):
            return "repository"
        if host == "arxiv.org" and path_parts and path_parts[0] in {"abs", "pdf"}:
            return "paper"
        return self.result_type

    async def _prepare_candidates(
        self,
        candidates: list[dict[str, str]],
        limit: int,
        *,
        base_url: str = "",
    ) -> list[dict[str, str]]:
        prepared_candidates = await asyncio.gather(
            *(self._prepare_with_timeout(item) for item in candidates[:limit])
        )
        return [prepared for prepared in prepared_candidates if prepared is not None]

    async def _prepare_item(self, item: dict[str, str]) -> dict[str, str] | None:
        return item

    async def _prepare_with_timeout(self, item: dict[str, str]) -> dict[str, str] | None:
        try:
            async with asyncio.timeout(6):
                return await self._prepare_item(item)
        except (TimeoutError, httpx.HTTPError):
            return None

    def _is_empty_results_page(self, document, request: SearchRequest) -> bool:
        """Return True when the search engine validly reports zero matching results."""
        return False

    @staticmethod
    def _is_access_denied(document) -> bool:
        if document.status_code in {403, 429}:
            return True
        final_url = str(document.final_url).casefold()
        if "google.com/sorry/" in final_url or "sorry/index" in final_url:
            return True
        source = (document.raw_html or "").casefold()
        markers = (
            "our systems have detected unusual traffic",
            "unusual traffic from your computer network",
            "verify you are human",
            "captcha-delivery.com",
            "g-recaptcha",
            "recaptcha/api",
            "cf-chl-",
            "anomaly-modal",
            "unfortunately, bots use duckduckgo too",
            "error-lite+",
        )
        return any(marker in source for marker in markers)

    @staticmethod
    def _is_transport_route_error(error: Exception) -> bool:
        if isinstance(error, TimeoutError):
            return True
        detail = (str(error) or "").casefold()
        markers = (
            "curl: (35)", "curl: (28)", "curl: (56)", "curl: (7)", "tls connect error",
            "openssl", "connection_closed", "connection_reset", "err_connection_",
            "err_tunnel_", "err_proxy_", "err_timed_out", "err_ssl_", "timed out",
        )
        return any(marker in detail for marker in markers)
