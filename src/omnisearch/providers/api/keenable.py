import asyncio
import re
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from omnisearch.domain.enums import AdapterReliability, Channel, SourceCategory
from omnisearch.domain.models import ProviderCapabilities, SearchRequest, SearchResult
from omnisearch.providers.base import ProviderAdapter, ProviderError

_DEFAULT_BASE_URL = "https://api.keenable.ai"


def _normalize_site(raw: str | None) -> str | None:
    if not raw or not raw.strip():
        return None
    cleaned = raw.strip()
    if "://" in cleaned:
        host = urlsplit(cleaned).hostname or ""
    else:
        host = re.split(r"[/?#]", cleaned, maxsplit=1)[0].split(":", maxsplit=1)[0]
    host = host.lower().lstrip("*.").rstrip(".")
    return host or None


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _classify_http_error(response: httpx.Response) -> ProviderError:
    msg = f"Keenable returned HTTP {response.status_code}"
    code_detail = ""
    try:
        body = response.json()
        if isinstance(body, dict):
            msg = str(body.get("message") or body.get("error") or msg).strip()
            code_detail = str(body.get("code") or "").strip()
    except ValueError:
        pass
    if code_detail:
        msg = f"{msg} ({code_detail})"
    status = response.status_code
    if status == 429:
        return ProviderError("RATE_LIMITED", msg, retryable=True)
    if status == 402:
        return ProviderError("QUOTA_EXCEEDED", msg, retryable=False)
    if status in {401, 403}:
        return ProviderError("AUTH_ERROR", msg, retryable=False)
    if status == 400:
        return ProviderError("INVALID_REQUEST", msg, retryable=False)
    if status >= 500:
        return ProviderError("UPSTREAM_ERROR", msg, retryable=True)
    return ProviderError("INVALID_REQUEST", msg, retryable=False)


class KeenableSearchAdapter(ProviderAdapter):
    """Independent web search API adapter for Keenable (keyless by default)."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        api_key: str | None = None,
        base_url: str = _DEFAULT_BASE_URL,
        app_title: str = "OmniSearch",
        timeout_seconds: float = 15.0,
        fallback_proxy_resolver: Callable[[], str | None] | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.enabled = enabled
        self.api_key = api_key.strip() if api_key and api_key.strip() else None
        self.base_url = (base_url.strip().rstrip("/") if base_url else "") or _DEFAULT_BASE_URL
        self.app_title = (app_title.strip() if app_title else "") or "OmniSearch"
        self.timeout_seconds = timeout_seconds
        self._fallback_proxy_resolver = fallback_proxy_resolver
        self._client = client
        self._owns_client = client is None

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            source_id="keenable",
            adapter_id="keenable_api",
            category=SourceCategory.WEB,
            channel=Channel.API,
            supported_languages={"*"},
            search_capabilities={"web", "news", "documentation"},
            supports_pagination=True,
            supports_date_filter=True,
            supports_domain_filter=True,
            max_concurrency=3,
            requires_credentials=False,
            backend="keenable",
            reliability_class=AdapterReliability.PUBLIC_API,
        )

    @property
    def is_configured(self) -> bool:
        return self.enabled

    @property
    def min_request_interval_seconds(self) -> float:
        return 0.0 if self.api_key else 0.3

    async def healthcheck(self) -> bool:
        return self.enabled

    def _endpoint_and_headers(self) -> tuple[str, dict[str, str]]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "OmniSearch/0.5.3 Keenable client",
        }
        if self.api_key:
            headers["X-API-Key"] = self.api_key
            return f"{self.base_url}/v1/search", headers
        headers["X-Keenable-Title"] = self.app_title
        return f"{self.base_url}/v1/search/public", headers

    def _http_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.timeout_seconds,
                trust_env=True,
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
        return self._client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _post(
        self,
        client: httpx.AsyncClient,
        endpoint: str,
        headers: dict[str, str],
        body: dict[str, Any],
        max_attempts: int,
    ) -> httpx.Response:
        response: httpx.Response | None = None
        for attempt in range(max_attempts):
            try:
                response = await client.post(endpoint, headers=headers, json=body)
            except httpx.HTTPError as error:
                if attempt + 1 >= max_attempts:
                    raise ProviderError("UPSTREAM_ERROR", str(error), retryable=True) from error
                await asyncio.sleep(0.5 * (2**attempt))
                continue
            if response.status_code != 429 and response.status_code < 500:
                return response
            if attempt + 1 >= max_attempts:
                return response
            await asyncio.sleep(0.5 * (2**attempt))
        assert response is not None
        return response

    async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
        if not self.enabled:
            raise ProviderError("NOT_CONFIGURED", "Keenable search is disabled")
        body: dict[str, Any] = {
            "query": request.query,
            "max_results": max(1, min(request.max_results, 20)),
            "snippet_max_length": 400,
        }
        site = _normalize_site(request.domain)
        if site:
            body["site"] = site
        if request.date_from is not None:
            body["published_after"] = request.date_from.astimezone(UTC).strftime("%Y-%m-%d")
        if request.date_to is not None:
            body["published_before"] = request.date_to.astimezone(UTC).strftime("%Y-%m-%d")
        endpoint, headers = self._endpoint_and_headers()
        try:
            response = await self._post(
                self._http_client(), endpoint, headers, body, max_attempts=2
            )
        except ProviderError as primary_error:
            if self._fallback_proxy_resolver is None:
                raise
            proxy_url = await asyncio.to_thread(self._fallback_proxy_resolver)
            if not proxy_url:
                raise primary_error
            async with httpx.AsyncClient(
                timeout=min(self.timeout_seconds, 10.0),
                proxy=proxy_url,
                trust_env=False,
            ) as fallback_client:
                response = await self._post(
                    fallback_client, endpoint, headers, body, max_attempts=1
                )
        if response.status_code >= 400:
            raise _classify_http_error(response)
        try:
            payload = response.json()
        except ValueError as error:
            raise ProviderError("INVALID_RESPONSE", "invalid JSON from Keenable") from error
        if not isinstance(payload, dict):
            raise ProviderError("INVALID_RESPONSE", "unexpected JSON shape from Keenable")
        search_id = payload.get("id")
        mode = payload.get("mode")
        for item in payload.get("results") or []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            if not url:
                continue
            ext: dict[str, str] = {}
            if item.get("id"):
                ext["keenable_id"] = str(item["id"])
            raw_payload: dict[str, Any] = {
                "search_id": search_id,
                "mode": mode,
                "keyed": bool(self.api_key),
            }
            if item.get("acquired_at"):
                raw_payload["acquired_at"] = item["acquired_at"]
            yield SearchResult(
                source_id="keenable",
                adapter_id="keenable_api",
                channel=Channel.API,
                result_type="web_page",
                title=str(item.get("title") or "").strip() or url,
                url=url,
                original_language=request.language,
                snippet=(str(item["snippet"]).strip() or None) if item.get("snippet") else None,
                published_at=_parse_iso(item.get("published_at")),
                external_identifiers=ext,
                raw_payload=raw_payload,
            )
