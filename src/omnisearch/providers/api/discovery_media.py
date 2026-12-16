import asyncio
from collections.abc import AsyncIterator
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from omnisearch.domain.enums import Channel, SourceCategory
from omnisearch.domain.models import ProviderCapabilities, SearchRequest, SearchResult
from omnisearch.providers.api.base import HttpProvider
from omnisearch.providers.base import ProviderAdapter, ProviderError

__all__ = [
    "GdeltAdapter",
    "InternetArchiveAdapter",
    "YouTubeAdapter",
    "YtDlpYouTubeAdapter",
    "_iso",
]


def _iso(value: str | None) -> datetime | None:
    if not value:
        return None
    with suppress(ValueError):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return None


class GdeltAdapter(HttpProvider, ProviderAdapter):
    endpoint = "https://api.gdeltproject.org/api/v2/doc/doc"
    min_interval_seconds = 5.0

    def __init__(self, *, client=None) -> None:
        # GDELT can stall while overloaded. Keep both attempts inside the
        # search service's 20 second API budget instead of letting one request
        # consume the entire provider slot.
        super().__init__(client=client, timeout_seconds=8.0, max_attempts=2)

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            source_id="gdelt",
            adapter_id="gdelt_doc_api",
            category=SourceCategory.WEB,
            channel=Channel.API,
            supported_languages={"*"},
            search_capabilities={"news", "event", "global_media"},
            supports_date_filter=True,
            max_concurrency=2,
            backend="gdelt_doc_2",
        )

    async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
        payload = await self._get_json(
            self.endpoint,
            params={
                "query": request.query,
                "mode": "artlist",
                "format": "json",
                "sort": "HybridRel",
                "maxrecords": min(250, request.max_results),
            },
        )
        for item in payload.get("articles", [])[: request.max_results]:
            url = item.get("url")
            if not url:
                continue
            yield SearchResult(
                source_id="gdelt",
                adapter_id="gdelt_doc_api",
                channel=Channel.API,
                result_type="news_article",
                title=item.get("title") or "Untitled article",
                url=url,
                original_language=item.get("language"),
                snippet=None,
                published_at=_iso(item.get("seendate")),
                external_identifiers={},
                raw_payload={
                    "domain": item.get("domain"),
                    "source_country": item.get("sourcecountry"),
                    "social_image": item.get("socialimage"),
                },
            )


class InternetArchiveAdapter(HttpProvider, ProviderAdapter):
    endpoint = "https://archive.org/advancedsearch.php"

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            source_id="internet_archive",
            adapter_id="internet_archive_api",
            category=SourceCategory.WEB,
            channel=Channel.API,
            supported_languages={"*"},
            search_capabilities={"archive", "historical_document", "media", "metadata"},
            supports_pagination=True,
            max_concurrency=2,
            backend="internet_archive_advanced_search",
        )

    async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
        payload = await self._get_json(
            self.endpoint,
            params={
                "q": request.query,
                "fl[]": ["identifier", "title", "description", "creator", "date", "mediatype"],
                "rows": request.max_results,
                "page": int(request.cursor or 1),
                "output": "json",
            },
        )
        for item in (payload.get("response") or {}).get("docs", []):
            identifier = item.get("identifier")
            if not identifier:
                continue
            creator = item.get("creator") or []
            if isinstance(creator, str):
                creator = [creator]
            description = item.get("description")
            if isinstance(description, list):
                description = " ".join(str(value) for value in description)
            yield SearchResult(
                source_id="internet_archive",
                adapter_id="internet_archive_api",
                channel=Channel.API,
                result_type=item.get("mediatype") or "archive_item",
                title=item.get("title") or identifier,
                url=f"https://archive.org/details/{quote(identifier, safe='')}",
                original_language=None,
                snippet=str(description)[:2000] if description else None,
                published_at=_iso(item.get("date")),
                authors=[str(value) for value in creator],
                external_identifiers={"internet_archive": identifier},
                raw_payload={"media_type": item.get("mediatype")},
            )


class YtDlpYouTubeAdapter(ProviderAdapter):
    """No-key YouTube search using yt-dlp's maintained source extractor."""

    min_interval_seconds = 1.0

    def __init__(self, *, fallback: ProviderAdapter | None = None) -> None:
        self.fallback = fallback

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            source_id="youtube",
            adapter_id="youtube_yt_dlp",
            category=SourceCategory.WEB,
            channel=Channel.API,
            supported_languages={"*"},
            search_capabilities={"video", "channel", "first_party_statement"},
            supports_pagination=False,
            supports_date_filter=False,
            max_concurrency=1,
            backend="yt_dlp",
        )

    async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
        try:
            payload = await asyncio.to_thread(
                self._extract_search, request.query, request.max_results
            )
        except (DownloadError, OSError, RuntimeError) as error:
            if self.fallback is None:
                raise ProviderError("SOURCE_CLIENT_ERROR", str(error), retryable=True) from error
            async for result in self.fallback.search(request):
                result.raw_payload["api_fallback_reason"] = "SOURCE_CLIENT_ERROR"
                result.raw_payload["source_client_error"] = str(error)[:500]
                yield result
            return

        for item in (payload.get("entries") or [])[: request.max_results]:
            if not isinstance(item, dict):
                continue
            video_id = item.get("id")
            title = item.get("title")
            if not video_id or not title:
                continue
            timestamp = item.get("timestamp")
            published_at = (
                datetime.fromtimestamp(timestamp, UTC)
                if isinstance(timestamp, int | float)
                else None
            )
            yield SearchResult(
                source_id="youtube",
                adapter_id="youtube_yt_dlp",
                channel=Channel.API,
                result_type="video",
                title=title,
                url=f"https://www.youtube.com/watch?v={video_id}",
                original_language=item.get("language"),
                snippet=item.get("description"),
                published_at=published_at,
                authors=[item.get("channel") or item.get("uploader") or ""],
                external_identifiers={"youtube_video_id": video_id},
                raw_payload={
                    "channel_id": item.get("channel_id"),
                    "duration": item.get("duration"),
                    "view_count": item.get("view_count"),
                    "availability": item.get("availability"),
                },
            )

    @staticmethod
    def _extract_search(query: str, limit: int) -> dict[str, Any]:
        options: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": "in_playlist",
            "ignoreerrors": True,
            "socket_timeout": 10,
            "retries": 1,
            "extractor_retries": 1,
            "playlistend": limit,
        }
        with YoutubeDL(options) as downloader:
            payload = downloader.extract_info(f"ytsearch{limit}:{query}", download=False)
        if not isinstance(payload, dict):
            raise RuntimeError("yt-dlp returned an unexpected search response")
        return payload


class YouTubeAdapter(HttpProvider, ProviderAdapter):
    endpoint = "https://www.googleapis.com/youtube/v3/search"

    def __init__(
        self, *, api_key: str | None = None, fallback: ProviderAdapter | None = None, client=None
    ) -> None:
        super().__init__(client=client)
        self.api_key = api_key
        self.fallback = fallback

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            source_id="youtube",
            adapter_id="youtube_data_api",
            category=SourceCategory.WEB,
            channel=Channel.API,
            supported_languages={"*"},
            search_capabilities={"video", "channel", "first_party_statement"},
            supports_pagination=True,
            supports_date_filter=True,
            max_concurrency=2,
            requires_credentials=True,
            backend="youtube_data_api_v3",
        )

    async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
        if not self.api_key:
            raise ProviderError("NOT_CONFIGURED", "YouTube API key is not configured")
        params: dict[str, Any] = {
            "key": self.api_key,
            "part": "snippet",
            "q": request.query,
            "type": "video",
            "maxResults": min(50, request.max_results),
            "order": "relevance",
        }
        if request.cursor:
            params["pageToken"] = request.cursor
        if request.date_from:
            params["publishedAfter"] = request.date_from.isoformat()
        if request.date_to:
            params["publishedBefore"] = request.date_to.isoformat()
        try:
            payload = await self._get_json(self.endpoint, params=params)
        except ProviderError as error:
            if self.fallback is None or error.code not in {
                "PAYMENT_REQUIRED",
                "ACCESS_DENIED",
                "RATE_LIMITED",
                "TIMEOUT",
                "UPSTREAM_ERROR",
            }:
                raise
            async for result in self.fallback.search(request):
                result.raw_payload["api_fallback_reason"] = error.code
                yield result
            return
        for item in payload.get("items", []):
            video_id = (item.get("id") or {}).get("videoId")
            snippet = item.get("snippet") or {}
            if not video_id:
                continue
            yield SearchResult(
                source_id="youtube",
                adapter_id="youtube_data_api",
                channel=Channel.API,
                result_type="video",
                title=snippet.get("title") or "Untitled video",
                url=f"https://www.youtube.com/watch?v={video_id}",
                original_language=None,
                snippet=snippet.get("description"),
                published_at=_iso(snippet.get("publishedAt")),
                authors=[snippet.get("channelTitle", "")],
                external_identifiers={"youtube_video_id": video_id},
                raw_payload={"channel_id": snippet.get("channelId")},
            )
