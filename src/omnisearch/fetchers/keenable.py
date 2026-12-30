import asyncio
from collections.abc import Callable
from typing import Any

import httpx

from omnisearch.fetchers.base import ContentFetcher, FetchPolicyError
from omnisearch.fetchers.models import FetchedDocument, FetchMode, FetchRequest
from omnisearch.security import UnsafeUrlError, validate_public_url

_DEFAULT_BASE_URL = "https://api.keenable.ai"
_BATCH_SIZE = 5


class KeenableUnavailable(RuntimeError):
    pass


class KeenableFetcher(ContentFetcher):
    """Fast public Markdown fetcher backed by Keenable's /v1/fetch endpoint."""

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
    def is_configured(self) -> bool:
        return bool(self.enabled and self.base_url)

    @property
    def is_keyed(self) -> bool:
        return bool(self.api_key)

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

    def _endpoint_and_headers(self) -> tuple[str, dict[str, str]]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.api_key:
            headers["X-API-Key"] = self.api_key
            return f"{self.base_url}/v1/fetch", headers
        headers["X-Keenable-Title"] = self.app_title
        return f"{self.base_url}/v1/fetch/public", headers

    async def healthcheck(self) -> bool:
        return self.is_configured

    async def _post_urls(self, urls: list[str], timeout_seconds: float) -> list[dict[str, Any]]:
        endpoint, headers = self._endpoint_and_headers()
        payload = {"urls": urls}
        try:
            response = await self._http_client().post(
                endpoint, headers=headers, json=payload, timeout=timeout_seconds
            )
        except httpx.HTTPError as primary_error:
            if self._fallback_proxy_resolver is None:
                raise KeenableUnavailable(
                    f"Keenable fetch request error: {primary_error}"
                ) from primary_error
            proxy_url = await asyncio.to_thread(self._fallback_proxy_resolver)
            if not proxy_url:
                raise KeenableUnavailable(
                    f"Keenable fetch request error: {primary_error}"
                ) from primary_error
            try:
                async with httpx.AsyncClient(
                    timeout=min(timeout_seconds, 10.0),
                    proxy=proxy_url,
                    trust_env=False,
                ) as fallback_client:
                    response = await fallback_client.post(endpoint, headers=headers, json=payload)
            except httpx.HTTPError as fallback_error:
                raise KeenableUnavailable(
                    f"Keenable fetch request error: {fallback_error}"
                ) from fallback_error
        if response.status_code >= 400:
            raise KeenableUnavailable(f"Keenable fetch HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError as error:
            raise KeenableUnavailable("Keenable fetch returned invalid JSON") from error
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list) or not results:
            raise KeenableUnavailable("Keenable fetch returned empty results")
        return results

    async def _item_to_document(
        self, request_url: str, item: Any
    ) -> FetchedDocument:
        if not isinstance(item, dict):
            raise KeenableUnavailable("Keenable fetch returned invalid result entry")
        err = item.get("error")
        if isinstance(err, dict):
            code = err.get("code") or "error"
            msg = err.get("message") or "fetch failed"
            raise KeenableUnavailable(f"Keenable fetch error ({code}): {msg}")
        content = str(item.get("content") or "").strip()
        if not content:
            raise KeenableUnavailable("Keenable fetch returned empty content")
        final_url = str(item.get("url") or "").strip() or request_url
        await validate_public_url(final_url)
        return FetchedDocument(
            url=request_url,
            final_url=final_url,
            mode=FetchMode.KEENABLE,
            status_code=200,
            content_type="text/markdown",
            markdown=content,
            metadata={
                "engine": "keenable",
                "title": item.get("title"),
                "keyed": bool(self.api_key),
                "truncated": bool(item.get("truncated")),
                "total_chars": item.get("total_chars"),
            },
        )

    async def fetch(self, request: FetchRequest) -> FetchedDocument:
        if request.mode is not FetchMode.KEENABLE:
            raise FetchPolicyError("KeenableFetcher only accepts keenable mode")
        await validate_public_url(str(request.url))
        if not self.is_configured:
            raise KeenableUnavailable("Keenable fetcher is disabled")

        timeout_seconds = min(self.timeout_seconds, max(1.0, request.timeout_ms / 1000.0))
        items = await self._post_urls([str(request.url)], timeout_seconds)
        return await self._item_to_document(str(request.url), items[0])

    async def fetch_batch(
        self, urls: list[str], *, timeout_ms: int = 15_000
    ) -> tuple[dict[str, FetchedDocument], dict[str, Exception]]:
        docs: dict[str, FetchedDocument] = {}
        errors: dict[str, Exception] = {}
        if not self.is_configured:
            for u in urls:
                errors[u] = KeenableUnavailable("Keenable fetcher is disabled")
            return docs, errors

        timeout_seconds = min(self.timeout_seconds, max(1.0, timeout_ms / 1000.0))
        valid: list[str] = []
        seen: set[str] = set()
        for raw in urls:
            if raw in seen:
                continue
            seen.add(raw)
            try:
                await validate_public_url(raw)
            except Exception as error:
                errors[raw] = error
                continue
            valid.append(raw)

        for start in range(0, len(valid), _BATCH_SIZE):
            chunk = valid[start : start + _BATCH_SIZE]
            try:
                items = await self._post_urls(chunk, timeout_seconds)
            except Exception as error:
                for u in chunk:
                    errors[u] = error
                continue
            exact: dict[str, Any] = {}
            for item in items:
                if isinstance(item, dict):
                    key = str(item.get("url") or "").strip()
                    if key:
                        exact[key] = item
                        exact[key.rstrip("/")] = item
            matched: dict[str, Any] = {}
            used_pos: set[int] = set()
            for idx, req_url in enumerate(chunk):
                if req_url in exact:
                    matched[req_url] = exact[req_url]
                    if (
                        idx < len(items)
                        and isinstance(items[idx], dict)
                        and str(items[idx].get("url") or "").strip().rstrip("/")
                        == req_url.rstrip("/")
                    ):
                        used_pos.add(idx)
                elif req_url.rstrip("/") in exact:
                    matched[req_url] = exact[req_url.rstrip("/")]
                elif idx < len(items) and idx not in used_pos and len(items) == len(chunk):
                    matched[req_url] = items[idx]
                    used_pos.add(idx)
            for req_url in chunk:
                if req_url not in matched:
                    errors[req_url] = KeenableUnavailable(
                        "Keenable fetch returned no result for URL"
                    )
                    continue
                try:
                    docs[req_url] = await self._item_to_document(req_url, matched[req_url])
                except (UnsafeUrlError, KeenableUnavailable, Exception) as error:
                    errors[req_url] = error
        return docs, errors
