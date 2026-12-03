from typing import Any
from urllib.parse import urlsplit

import httpx

from omnisearch.fetchers.base import ContentFetcher, FetchPolicyError
from omnisearch.fetchers.models import FetchedDocument, FetchMode, FetchRequest
from omnisearch.security import UnsafeUrlError, validate_public_url

_DEFAULT_CLOUD_URL = "https://api.firecrawl.dev"
_CLOUD_HOST = "api.firecrawl.dev"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_SCRAPE_LINKS = 500
_MAX_RAW_LINK_SCAN = 2000


class FirecrawlUnavailable(RuntimeError):
    pass


class FirecrawlFetcher(ContentFetcher):
    """Optional Tier-5 Firecrawl HTTP adapter (zero AGPL source bundling)."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout_seconds: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._raw_base_url = base_url.strip().rstrip("/") if base_url and base_url.strip() else None
        self.api_key = api_key.strip() if api_key and api_key.strip() else None
        self.timeout_seconds = timeout_seconds
        self._client = client

    @property
    def is_configured(self) -> bool:
        return bool(self._raw_base_url or self.api_key)

    @property
    def base_url(self) -> str | None:
        if self._raw_base_url:
            return self._raw_base_url
        if self.api_key:
            return _DEFAULT_CLOUD_URL
        return None

    @property
    def target_kind(self) -> str | None:
        url = self.base_url
        if url is None:
            return None
        host = (urlsplit(url).hostname or "").lower()
        if host in _LOOPBACK_HOSTS:
            return "local"
        if self._raw_base_url and host != _CLOUD_HOST:
            return "self_hosted"
        return "cloud"

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def _post_json(
        self,
        path: str,
        payload: dict[str, Any],
        timeout_seconds: float,
    ) -> dict[str, Any]:
        if not self.is_configured or self.base_url is None:
            raise FirecrawlUnavailable("Firecrawl adapter is not configured")
        endpoint = f"{self.base_url}{path}"
        try:
            if self._client is not None:
                response = await self._client.post(
                    endpoint,
                    headers=self._headers(),
                    json=payload,
                    timeout=timeout_seconds,
                )
            else:
                async with httpx.AsyncClient(timeout=timeout_seconds, trust_env=False) as client:
                    response = await client.post(endpoint, headers=self._headers(), json=payload)
        except httpx.HTTPError as error:
            raise FirecrawlUnavailable(f"Firecrawl request error: {error}") from error
        if response.status_code >= 400:
            raise FirecrawlUnavailable(f"Firecrawl returned HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError as error:
            raise FirecrawlUnavailable("Firecrawl returned invalid JSON payload") from error
        if not isinstance(data, dict):
            raise FirecrawlUnavailable("Firecrawl returned non-object JSON payload")
        if data.get("success") is False:
            raise FirecrawlUnavailable(str(data.get("error") or "Firecrawl request failed"))
        return data

    async def fetch(self, request: FetchRequest) -> FetchedDocument:
        if request.mode is not FetchMode.FIRECRAWL:
            raise FetchPolicyError("FirecrawlFetcher only accepts firecrawl mode")
        await validate_public_url(str(request.url))
        if not self.is_configured:
            raise FirecrawlUnavailable("Firecrawl adapter is not configured")

        timeout_seconds = max(self.timeout_seconds, request.timeout_ms / 1000.0)
        body = await self._post_json(
            "/v2/scrape",
            {
                "url": str(request.url),
                "formats": ["markdown", "html", "links"],
                "onlyMainContent": request.main_content_only,
                "timeout": request.timeout_ms,
            },
            timeout_seconds=timeout_seconds,
        )
        data = body.get("data")
        if not isinstance(data, dict):
            raise FirecrawlUnavailable("Firecrawl scrape response missing data object")

        meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        for key in ("sourceURL", "url"):
            candidate_meta_url = meta.get(key)
            if isinstance(candidate_meta_url, str) and candidate_meta_url.strip():
                await validate_public_url(candidate_meta_url.strip())
        meta_url = meta.get("url")
        source_url = meta.get("sourceURL")
        final_url = str(
            (meta_url if isinstance(meta_url, str) and meta_url.strip() else None)
            or (source_url if isinstance(source_url, str) and source_url.strip() else None)
            or request.url
        ).strip()
        await validate_public_url(final_url)

        markdown = str(data.get("markdown") or "").strip()
        raw_html = data.get("html") if isinstance(data.get("html"), str) else None
        raw_links: list[str] = []
        seen_links: set[str] = set()
        raw_links_payload = data.get("links")
        link_items = raw_links_payload if isinstance(raw_links_payload, list) else []
        for scanned, item in enumerate(link_items):
            if len(raw_links) >= _MAX_SCRAPE_LINKS or scanned >= _MAX_RAW_LINK_SCAN:
                break
            if not isinstance(item, str):
                continue
            candidate = item.strip()
            if not candidate or candidate in seen_links:
                continue
            try:
                await validate_public_url(candidate)
            except UnsafeUrlError:
                continue
            seen_links.add(candidate)
            raw_links.append(candidate)
        status_code = int(meta.get("statusCode") or 200)
        return FetchedDocument(
            url=request.url,
            final_url=final_url,
            mode=FetchMode.FIRECRAWL,
            status_code=status_code,
            content_type="text/markdown",
            markdown=markdown,
            raw_html=raw_html,
            metadata={
                "engine": "firecrawl",
                "firecrawl_target": self.target_kind,
                "title": meta.get("title"),
                "links": raw_links,
            },
        )

    async def map_urls(
        self,
        url: str,
        *,
        search: str | None = None,
        limit: int = 200,
        include_subdomains: bool = False,
    ) -> list[str]:
        await validate_public_url(url)
        if not self.is_configured:
            raise FirecrawlUnavailable("Firecrawl adapter is not configured")

        payload: dict[str, Any] = {
            "url": url,
            "limit": limit,
            "includeSubdomains": include_subdomains,
        }
        if search:
            payload["search"] = search
        body = await self._post_json("/v2/map", payload, timeout_seconds=self.timeout_seconds)
        raw_links = body.get("links")
        if raw_links is None and isinstance(body.get("data"), dict):
            raw_links = body["data"].get("links")
        if not isinstance(raw_links, list):
            return []

        validated: list[str] = []
        seen: set[str] = set()
        max_scan = max(limit * 3, _MAX_RAW_LINK_SCAN)
        for scanned, entry in enumerate(raw_links):
            if len(validated) >= limit or scanned >= max_scan:
                break
            candidate = entry.get("url") if isinstance(entry, dict) else entry
            if not isinstance(candidate, str) or not candidate.strip():
                continue
            normalized = candidate.strip()
            if normalized in seen:
                continue
            try:
                await validate_public_url(normalized)
            except UnsafeUrlError:
                continue
            seen.add(normalized)
            validated.append(normalized)
        return validated

    async def healthcheck(self) -> bool:
        if not self.is_configured or self.base_url is None:
            return False
        if self.target_kind == "cloud":
            return bool(self.api_key)
        try:
            if self._client is not None:
                response = await self._client.get(self.base_url, timeout=2.0)
            else:
                async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
                    response = await client.get(self.base_url)
            return response.status_code < 500
        except Exception:
            return False
