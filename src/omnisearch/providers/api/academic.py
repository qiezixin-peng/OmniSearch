import asyncio
import re
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from xml.etree import ElementTree

import httpx
from selectolax.parser import HTMLParser

from omnisearch.domain.enums import Channel, SourceCategory
from omnisearch.domain.models import ProviderCapabilities, SearchRequest, SearchResult
from omnisearch.providers.api.base import HttpProvider
from omnisearch.providers.base import ProviderAdapter, ProviderError

_ARXIV_ID = re.compile(
    r"(?<![\d.])((?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7}))(?:v\d+)?\b",
    re.IGNORECASE,
)


def _date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


class ArxivAdapter(HttpProvider, ProviderAdapter):
    endpoint = "https://export.arxiv.org/api/query"
    min_interval_seconds = 3.0

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        index_fallback: ProviderAdapter | None = None,
        fallback_proxy_resolver: Callable[[], str | None] | None = None,
    ) -> None:
        # export.arxiv.org is frequently rate-limited on shared exits. Fail fast
        # there and use arXiv's own live search page as the same-source fallback,
        # instead of consuming the whole provider latency budget in retries.
        super().__init__(
            client=client,
            user_agent="OmniSearch/0.1 arXiv research client",
            timeout_seconds=7.0,
            trust_environment_proxy=True,
            max_attempts=1,
            fallback_proxy_resolver=fallback_proxy_resolver,
        )
        self._index_fallback = index_fallback

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            source_id="arxiv",
            adapter_id="arxiv_api",
            category=SourceCategory.ACADEMIC,
            channel=Channel.API,
            supported_languages={"*"},
            search_capabilities={"paper", "author", "category"},
            supports_pagination=True,
            supports_date_filter=False,
            max_concurrency=1,
            backend="arxiv",
        )

    async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
        start = int(request.cursor or 0)
        identifier_match = _ARXIV_ID.search(request.query)
        params: dict[str, object] = {
            "start": start,
            "max_results": request.max_results,
            "sortBy": "relevance",
        }
        if identifier_match:
            params["id_list"] = identifier_match.group(1)
        else:
            params["search_query"] = f"all:{self._sanitize_query(request.query)}"
        try:
            xml = await self._get_text(
                self.endpoint,
                params=params,
                headers={"Accept": "application/atom+xml"},
            )
        except ProviderError as api_error:
            if self._index_fallback is not None:
                found = False
                try:
                    async with asyncio.timeout(5.0):
                        async for item in self._search_index(request, api_error):
                            found = True
                            yield item
                except (ProviderError, TimeoutError):
                    pass
                if found:
                    return
            async for item in self._search_html(request, api_error):
                yield item
            return
        try:
            root = ElementTree.fromstring(xml)
        except ElementTree.ParseError as error:
            raise ProviderError("INVALID_RESPONSE", "invalid arXiv Atom response") from error
        atom = "{http://www.w3.org/2005/Atom}"
        arxiv = "{http://arxiv.org/schemas/atom}"
        for entry in root.findall(f"{atom}entry"):
            entry_url = (entry.findtext(f"{atom}id") or "").strip()
            if not entry_url:
                continue
            versioned_identifier = entry_url.rsplit("/", 1)[-1]
            identifier = re.sub(r"v\d+$", "", versioned_identifier, flags=re.IGNORECASE)
            yield SearchResult(
                source_id="arxiv",
                adapter_id="arxiv_api",
                channel=Channel.API,
                result_type="paper",
                title=" ".join((entry.findtext(f"{atom}title") or "").split()),
                url=entry_url,
                original_language="en",
                snippet=" ".join((entry.findtext(f"{atom}summary") or "").split()),
                published_at=_date(entry.findtext(f"{atom}published")),
                authors=[
                    author.findtext(f"{atom}name") or ""
                    for author in entry.findall(f"{atom}author")
                ],
                external_identifiers={"arxiv": identifier},
                raw_payload={
                    "versioned_arxiv_id": versioned_identifier,
                    "categories": [
                        node.attrib.get("term", "")
                        for node in entry.findall(f"{atom}category")
                    ],
                    "doi": entry.findtext(f"{arxiv}doi"),
                },
            )

    async def _search_index(
        self, request: SearchRequest, api_error: ProviderError
    ) -> AsyncIterator[SearchResult]:
        assert self._index_fallback is not None
        async for item in self._index_fallback.search(request):
            identifier = self._indexed_arxiv_id(item)
            if identifier is None:
                continue
            yield SearchResult(
                source_id="arxiv",
                adapter_id="arxiv_api",
                channel=Channel.API,
                result_type="paper",
                title=item.title,
                url=f"https://arxiv.org/abs/{identifier}",
                original_language=item.original_language or "en",
                snippet=item.snippet,
                published_at=item.published_at,
                authors=item.authors,
                external_identifiers={"arxiv": identifier},
                raw_payload={
                    **item.raw_payload,
                    "fallback_used": True,
                    "fallback_path": "openalex_arxiv_live_index",
                    "api_failure_code": api_error.code,
                },
            )

    @staticmethod
    def _indexed_arxiv_id(item: SearchResult) -> str | None:
        candidates = [
            item.url,
            item.external_identifiers.get("doi", ""),
            str(item.raw_payload.get("open_access") or ""),
        ]
        for value in candidates:
            match = _ARXIV_ID.search(str(value))
            if match:
                return re.sub(r"v\d+$", "", match.group(1), flags=re.IGNORECASE)
        return None

    @staticmethod
    def _sanitize_query(query: str) -> str:
        without_site = re.sub(r"(?i)(?:^|\s)site:\S+", " ", query)
        cleaned = " ".join(without_site.replace(":", " ").split())
        return cleaned or query.strip()

    async def _search_html(
        self, request: SearchRequest, api_error: ProviderError
    ) -> AsyncIterator[SearchResult]:
        html = await self._get_text(
            "https://arxiv.org/search/",
            params={
                "query": self._sanitize_query(request.query),
                "searchtype": "all",
                "abstracts": "show",
                "order": "-announced_date_first",
                "size": next((s for s in (25, 50, 100, 200) if s >= request.max_results), 25),
            },
            headers={"Accept": "text/html"},
        )
        tree = HTMLParser(html)
        for node in tree.css("li.arxiv-result")[: request.max_results]:
            link = node.css_first("p.list-title a")
            title_node = node.css_first("p.title")
            if link is None or title_node is None:
                continue
            url = link.attributes.get("href", "").strip()
            match = _ARXIV_ID.search(url)
            if not url or match is None:
                continue
            identifier = re.sub(r"v\d+$", "", match.group(1), flags=re.IGNORECASE)
            abstract = node.css_first("span.abstract-full") or node.css_first("span.abstract-short")
            yield SearchResult(
                source_id="arxiv",
                adapter_id="arxiv_api",
                channel=Channel.API,
                result_type="paper",
                title=" ".join(title_node.text().split()),
                url=url,
                original_language="en",
                snippet=" ".join(abstract.text().split()) if abstract else None,
                authors=[" ".join(author.text().split()) for author in node.css("p.authors a")],
                external_identifiers={"arxiv": identifier},
                raw_payload={
                    "fallback_used": True,
                    "fallback_path": "arxiv_live_search",
                    "api_failure_code": api_error.code,
                },
            )


class CrossrefAdapter(HttpProvider, ProviderAdapter):
    endpoint = "https://api.crossref.org/works"
    min_interval_seconds = 1.0

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        polite_email: str | None = None,
    ) -> None:
        # Stay inside both the API and Scholar recovery budgets. A 30-second
        # socket timeout made one transient TLS failure stall an entire turn.
        cleaned_email = polite_email.strip() if polite_email and polite_email.strip() else None
        user_agent = (
            f"OmniSearch/0.1 (mailto:{cleaned_email})" if cleaned_email else "OmniSearch/0.1"
        )
        super().__init__(
            client=client, timeout_seconds=8.0, max_attempts=2, user_agent=user_agent
        )
        self.polite_email = cleaned_email

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            source_id="crossref",
            adapter_id="crossref_api",
            category=SourceCategory.ACADEMIC,
            channel=Channel.API,
            supported_languages={"*"},
            search_capabilities={"paper", "doi", "author", "reference"},
            supports_pagination=True,
            supports_date_filter=True,
            max_concurrency=3,
            backend="crossref",
        )

    async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
        params: dict[str, object] = {
            "query.bibliographic": request.query,
            "rows": request.max_results,
            "select": "DOI,title,URL,author,published,abstract,type,subject",
        }
        if request.cursor:
            params["cursor"] = request.cursor
        if self.polite_email:
            params["mailto"] = self.polite_email
        payload = await self._get_json(self.endpoint, params=params)
        message = payload.get("message", {})
        for item in message.get("items", []):
            title_values = item.get("title") or []
            title = title_values[0] if title_values else item.get("DOI", "Untitled")
            url = item.get("URL") or f"https://doi.org/{item.get('DOI', '')}"
            date_parts = ((item.get("published") or {}).get("date-parts") or [[]])[0]
            published = None
            if date_parts:
                padded = [*date_parts, 1, 1][:3]
                published = datetime(padded[0], padded[1], padded[2])
            authors = [
                " ".join(filter(None, [author.get("given"), author.get("family")]))
                for author in item.get("author", [])
            ]
            yield SearchResult(
                source_id="crossref",
                adapter_id="crossref_api",
                channel=Channel.API,
                result_type=item.get("type", "paper"),
                title=title,
                url=url,
                original_language=None,
                snippet=item.get("abstract"),
                published_at=published,
                authors=authors,
                external_identifiers={"doi": item["DOI"]} if item.get("DOI") else {},
                raw_payload={"subjects": item.get("subject", [])},
            )


class OpenAlexAdapter(HttpProvider, ProviderAdapter):
    endpoint = "https://api.openalex.org/works"
    min_interval_seconds = 1.0

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        api_key: str | None = None,
        polite_email: str | None = None,
    ) -> None:
        # Keep retries inside SearchService's 20-second API budget. OpenAlex can
        # return a long Retry-After on 429; three attempts would otherwise be
        # misreported by the outer deadline as TIMEOUT instead of RATE_LIMITED.
        cleaned_email = polite_email.strip() if polite_email and polite_email.strip() else None
        user_agent = (
            f"OmniSearch/0.1 (mailto:{cleaned_email})" if cleaned_email else "OmniSearch/0.1"
        )
        super().__init__(
            client=client, timeout_seconds=12.0, max_attempts=2, user_agent=user_agent
        )
        self.api_key = api_key
        self.polite_email = cleaned_email

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            source_id="openalex",
            adapter_id="openalex_api",
            category=SourceCategory.ACADEMIC,
            channel=Channel.API,
            supported_languages={"*"},
            search_capabilities={"paper", "author", "institution", "citation"},
            supports_pagination=True,
            supports_date_filter=True,
            max_concurrency=1,
            backend="openalex",
        )

    async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
        params: dict[str, object] = {
            "search": request.query,
            "per-page": request.max_results,
        }
        if request.cursor:
            params["cursor"] = request.cursor
        if self.api_key:
            params["api_key"] = self.api_key
        if self.polite_email:
            params["mailto"] = self.polite_email
        payload = await self._get_json(self.endpoint, params=params)
        for item in payload.get("results", []):
            doi = (item.get("doi") or "").removeprefix("https://doi.org/")
            primary = item.get("primary_location") or {}
            url = item.get("doi") or primary.get("landing_page_url") or item.get("id")
            if not url:
                continue
            yield SearchResult(
                source_id="openalex",
                adapter_id="openalex_api",
                channel=Channel.API,
                result_type=item.get("type", "paper"),
                title=item.get("display_name") or "Untitled",
                url=url,
                original_language=item.get("language"),
                published_at=_date(item.get("publication_date")),
                authors=[
                    (authorship.get("author") or {}).get("display_name", "")
                    for authorship in item.get("authorships", [])
                ],
                external_identifiers={
                    key: value
                    for key, value in {
                        "doi": doi,
                        "openalex": (item.get("id") or "").rsplit("/", 1)[-1],
                    }.items()
                    if value
                },
                raw_payload={
                    "cited_by_count": item.get("cited_by_count"),
                    "open_access": item.get("open_access"),
                    "topics": item.get("topics", []),
                },
            )
