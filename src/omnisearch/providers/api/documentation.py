from __future__ import annotations

import html
import re
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from urllib.parse import quote

import httpx

from omnisearch.domain.enums import Channel, SourceCategory
from omnisearch.domain.models import ProviderCapabilities, SearchRequest, SearchResult
from omnisearch.providers.api.base import HttpProvider
from omnisearch.providers.base import ProviderAdapter

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WIKI_LANGUAGES = frozenset({"zh", "en", "ja", "de", "fr", "es"})


def _clean_html_text(value: str | None) -> str:
    if not value:
        return ""
    stripped = _HTML_TAG_RE.sub("", html.unescape(value))
    return " ".join(stripped.split())


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


class WikipediaAdapter(HttpProvider, ProviderAdapter):
    min_interval_seconds = 0.5

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        fallback_proxy_resolver: Callable[[], str | None] | None = None,
    ) -> None:
        super().__init__(
            client=client,
            user_agent="OmniSearch/0.1 Wikipedia documentation client",
            timeout_seconds=10.0,
            trust_environment_proxy=True,
            max_attempts=2,
            fallback_proxy_resolver=fallback_proxy_resolver,
        )

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            source_id="wikipedia",
            adapter_id="wikipedia_api",
            category=SourceCategory.DOCUMENTATION,
            channel=Channel.API,
            supported_languages=set(_WIKI_LANGUAGES) | {"*"},
            search_capabilities={"documentation", "encyclopedia", "reference", "multilingual"},
            supports_pagination=True,
            max_concurrency=3,
            backend="wikipedia_action_api",
        )

    @staticmethod
    def _language_code(language: str | None) -> str:
        prefix = (language or "en").split("-", 1)[0].casefold()
        return prefix if prefix in _WIKI_LANGUAGES else "en"

    async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
        lang = self._language_code(request.language)
        endpoint = f"https://{lang}.wikipedia.org/w/api.php"
        payload = await self._get_json(
            endpoint,
            params={
                "action": "query",
                "list": "search",
                "srsearch": request.query,
                "srlimit": min(request.max_results, 20),
                "sroffset": int(request.cursor or 0),
                "format": "json",
            },
        )
        for item in payload.get("query", {}).get("search", []):
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            slug = quote(title.replace(" ", "_"), safe="/():_-")
            pageid = item.get("pageid")
            identifiers = {"wikipedia_page_id": str(pageid)} if pageid is not None else {}
            yield SearchResult(
                source_id="wikipedia",
                adapter_id="wikipedia_api",
                channel=Channel.API,
                result_type="documentation",
                title=title,
                url=f"https://{lang}.wikipedia.org/wiki/{slug}",
                original_language=lang,
                snippet=_clean_html_text(item.get("snippet")) or None,
                published_at=_parse_iso_datetime(item.get("timestamp")),
                external_identifiers=identifiers,
                raw_payload={
                    "pageid": pageid,
                    "wordcount": item.get("wordcount"),
                    "size": item.get("size"),
                },
            )


class MdnDocsAdapter(HttpProvider, ProviderAdapter):
    endpoint = "https://developer.mozilla.org/api/v1/search"
    min_interval_seconds = 0.5

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        fallback_proxy_resolver: Callable[[], str | None] | None = None,
    ) -> None:
        super().__init__(
            client=client,
            user_agent="OmniSearch/0.1 MDN Web Docs client",
            timeout_seconds=10.0,
            trust_environment_proxy=True,
            max_attempts=2,
            fallback_proxy_resolver=fallback_proxy_resolver,
        )

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            source_id="mdn",
            adapter_id="mdn_api",
            category=SourceCategory.DOCUMENTATION,
            channel=Channel.API,
            supported_languages={"en", "zh", "*"},
            search_capabilities={"documentation", "reference", "web_standards", "api_docs"},
            supports_pagination=True,
            max_concurrency=3,
            backend="mdn_search_api",
        )

    @staticmethod
    def _locale_for_language(language: str | None) -> str:
        if (language or "").casefold().startswith("zh"):
            return "zh-CN"
        return "en-US"

    async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
        locale = self._locale_for_language(request.language)
        payload = await self._get_json(
            self.endpoint,
            params={
                "q": request.query,
                "size": min(request.max_results, 20),
                "page": max(1, int(request.cursor or 1)),
                "locale": locale,
            },
        )
        for item in payload.get("documents", []):
            title = str(item.get("title") or "").strip()
            mdn_url = str(item.get("mdn_url") or "").strip()
            if not title or not mdn_url.startswith("/"):
                continue
            slug = str(item.get("slug") or "").strip()
            identifiers = {"mdn_slug": slug} if slug else {}
            yield SearchResult(
                source_id="mdn",
                adapter_id="mdn_api",
                channel=Channel.API,
                result_type="documentation",
                title=title,
                url=f"https://developer.mozilla.org{mdn_url}",
                original_language=locale.split("-", 1)[0],
                snippet=str(item.get("summary") or "").strip() or None,
                external_identifiers=identifiers,
                raw_payload={
                    "locale": item.get("locale"),
                    "score": item.get("score"),
                    "popularity": item.get("popularity"),
                },
            )
