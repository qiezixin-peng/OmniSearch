import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

from pydantic import Field, HttpUrl

from omnisearch.domain.models import StrictModel
from omnisearch.fetchers import ContentFetcher, FetchMode, FetchPolicyError, FetchRequest
from omnisearch.observability import documents_fetched, tracer
from omnisearch.security import UnsafeUrlError, validate_public_url


def extract_pdf(content: bytes):
    """Lazy compatibility boundary so service startup does not import PyMuPDF."""
    from omnisearch.extractors.pdf import extract_pdf as parse_pdf

    return parse_pdf(content)


def extract_office(content: bytes, fmt: str | None = None):
    """Lazy boundary for OOXML office extraction."""
    from omnisearch.extractors.office import extract_office as parse_office

    return parse_office(content, fmt=fmt)


class AcquisitionRequest(StrictModel):
    url: HttpUrl
    max_bytes: int = Field(default=30 * 1024 * 1024, ge=1024, le=200 * 1024 * 1024)
    min_content_chars: int = Field(default=100, ge=0, le=10000)
    use_browser_fallback: bool = True
    use_firecrawl_fallback: bool = True
    solve_cloudflare: bool = True
    respect_robots_txt: bool = False


class AcquiredDocument(StrictModel):
    url: HttpUrl
    final_url: HttpUrl
    content_type: str | None = None
    acquisition_mode: str
    text: str
    pages: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class AcquisitionError(RuntimeError):
    pass


class _TerminalHttpStatusError(AcquisitionError):
    """Definitive missing-resource HTTP error (404/410) where retries cannot help."""


_TERMINAL_HTTP_STATUS_CODES = frozenset({404, 410})


def _is_garbage_interstitial(title: str | None, text: str, raw_html: str, final_url: str) -> bool:
    haystack = f"{title or ''}\n{text}\n{raw_html[:30000]}".lower()
    url_lower = final_url.lower()
    path_segments = [seg for seg in urlsplit(final_url).path.lower().split("/") if seg]
    if len(text) < 600 and (
        any(
            marker in haystack
            for marker in (
                "verify you are human",
                "checking your browser",
                "attention required! | cloudflare",
            )
        )
        or (
            "just a moment" in haystack
            and any(marker in haystack for marker in ("cf-chl-", "cf-turnstile", "cloudflare"))
        )
    ):
        return True
    if len(text) < 250 and (
        (
            ("accounts.google.com/" in url_lower or "accounts.google.com/" in haystack)
            and ("signin" in url_lower or "signin" in haystack or "sign in" in haystack)
        )
        or ("login" in path_segments and ("sign in" in haystack or "log in" in haystack))
    ):
        return True
    return len(text) < 200 and "window.$docsify" in raw_html.lower()


class DocumentAcquisitionService:
    def __init__(
        self,
        http_fetcher: ContentFetcher,
        chrome_fetcher: ContentFetcher,
        ego_fetcher: ContentFetcher | None,
        chrome_profile_root: Path,
        browser_fallback_fetchers: tuple[ContentFetcher, ...] = (),
        firecrawl_fetcher: ContentFetcher | None = None,
        *,
        ego_fallback_enabled: bool = True,
    ) -> None:
        self.http_fetcher = http_fetcher
        self.chrome_fetcher = chrome_fetcher
        self.browser_fetchers = (chrome_fetcher, *browser_fallback_fetchers)
        self.ego_fetcher = ego_fetcher
        self.ego_fallback_enabled = ego_fallback_enabled and ego_fetcher is not None
        self.chrome_profile_root = chrome_profile_root
        self.firecrawl_fetcher = firecrawl_fetcher
        self._robots_cache: dict[str, RobotFileParser | None] = {}

    async def fetch(self, command: AcquisitionRequest) -> AcquiredDocument:
        url = str(command.url)
        with tracer.start_as_current_span("document.fetch", attributes={"document.url": url}):
            document = await self._fetch(command, url)
            documents_fetched.add(1, {"acquisition.mode": document.acquisition_mode})
            return document

    async def _fetch(self, command: AcquisitionRequest, url: str) -> AcquiredDocument:
        await validate_public_url(url)
        if command.respect_robots_txt and not await self._can_fetch(url):
            raise FetchPolicyError(f"robots.txt disallows OmniSearch from fetching {url}")
        if self._looks_like_pdf(url):
            return await self._fetch_pdf(command)
        if self._looks_like_office(url):
            return await self._fetch_office(command)

        attempts: list[str] = []
        wikipedia_doc = await self._try_fetch_wikipedia(command, url, attempts)
        if wikipedia_doc is not None:
            return wikipedia_doc

        for mode, fetcher in self._fetch_chain(command):
            try:
                profile = None
                if mode is FetchMode.CHROME_MANAGED:
                    host = (urlsplit(url).hostname or "default").lower()
                    digest = hashlib.sha256(host.encode("utf-8")).hexdigest()[:16]
                    profile = str(self.chrome_profile_root / digest)
                fetched = await fetcher.fetch(
                    FetchRequest(
                        url=command.url,
                        mode=mode,
                        max_bytes=command.max_bytes,
                        chrome_user_data_dir=profile,
                        solve_cloudflare=command.solve_cloudflare,
                        network_idle=mode is not FetchMode.HTTP,
                        pierce_shadow=mode is not FetchMode.HTTP,
                        # Bound each backend independently so a slow HTTP
                        # response cannot consume the whole acquisition
                        # budget before browser fallbacks get a chance.
                        timeout_ms=(
                            12_000
                            if mode is FetchMode.HTTP
                            else 30_000
                            if mode is FetchMode.FIRECRAWL
                            else 15_000
                        ),
                    )
                )
                await validate_public_url(str(fetched.final_url))
                if fetched.status_code in _TERMINAL_HTTP_STATUS_CODES:
                    raise _TerminalHttpStatusError(f"HTTP status {fetched.status_code}")
                if fetched.status_code >= 400:
                    raise AcquisitionError(f"HTTP status {fetched.status_code}")
                if fetched.raw_bytes is not None:
                    if self._is_pdf_content(fetched.content_type, fetched.raw_bytes):
                        return self._acquired_pdf(command, fetched, attempts)
                    office_fmt = self._detect_office_format(
                        fetched.content_type,
                        fetched.raw_bytes,
                        str(fetched.final_url),
                    )
                    if office_fmt is not None:
                        return self._acquired_office(
                            command, fetched, office_fmt, attempts
                        )
                # HTML parsing pulls in lxml/trafilatura. Keep it out of API, MCP and
                # worker startup until a document really needs to be extracted.
                from omnisearch.extractors.html import extract_html, extract_links

                if fetched.mode is FetchMode.FIRECRAWL and fetched.markdown.strip():
                    text = fetched.markdown.strip()
                    metadata = {
                        "title": fetched.metadata.get("title"),
                        "extraction_strategy": "firecrawl_markdown",
                    }
                    links = list(fetched.metadata.get("links") or [])
                    if not links and fetched.raw_html:
                        links = extract_links(fetched.raw_html, str(fetched.final_url))
                    links = links[:100]
                else:
                    text, metadata = (
                        extract_html(fetched.raw_html or "", fetched.markdown)
                        if fetched.raw_html
                        else (fetched.markdown.strip(), {})
                    )
                    links = (
                        extract_links(fetched.raw_html, str(fetched.final_url))[:100]
                        if fetched.raw_html
                        else []
                    )
                if _is_garbage_interstitial(
                    metadata.get("title") or fetched.metadata.get("title"),
                    text,
                    fetched.raw_html or "",
                    str(fetched.final_url),
                ):
                    raise AcquisitionError(
                        "extracted content is an anti-bot challenge, login wall, "
                        "or unrendered shell"
                    )
                if len(text) < command.min_content_chars:
                    raise AcquisitionError("extracted content is too short")
                return AcquiredDocument(
                    url=command.url,
                    final_url=fetched.final_url,
                    content_type=fetched.content_type,
                    acquisition_mode=mode.value,
                    text=text,
                    metadata={
                        **fetched.metadata,
                        **metadata,
                        "links": links,
                        "attempts": attempts,
                    },
                )
            except (UnsafeUrlError, FetchPolicyError, _TerminalHttpStatusError):
                raise
            except Exception as error:
                attempts.append(f"{mode.value}: {type(error).__name__}: {error}")
        raise AcquisitionError("all acquisition modes failed; " + " | ".join(attempts))

    async def _try_fetch_wikipedia(
        self,
        command: AcquisitionRequest,
        url: str,
        attempts: list[str],
    ) -> AcquiredDocument | None:
        from omnisearch.extractors.wikipedia import (
            build_wikipedia_api_url,
            parse_wikipedia_api_payload,
            parse_wikipedia_url,
        )

        parsed = parse_wikipedia_url(url)
        if parsed is None:
            return None
        lang, title = parsed
        api_url = build_wikipedia_api_url(lang, title)
        try:
            await validate_public_url(api_url)
            fetched = await self.http_fetcher.fetch(
                FetchRequest(
                    url=api_url,
                    mode=FetchMode.HTTP,
                    max_bytes=command.max_bytes,
                    timeout_ms=12_000,
                )
            )
            await validate_public_url(str(fetched.final_url))
            if fetched.status_code >= 400:
                raise AcquisitionError(f"HTTP status {fetched.status_code}")
            payload = json.loads(fetched.raw_html or "")
            text, metadata = parse_wikipedia_api_payload(payload)
            if len(text) < command.min_content_chars:
                raise AcquisitionError("extracted Wikipedia content is too short")
            final_url = str(metadata.get("canonical_url") or command.url)
            await validate_public_url(final_url)
            return AcquiredDocument(
                url=command.url,
                final_url=final_url,
                content_type="application/json",
                acquisition_mode="wikipedia_api",
                text=text,
                metadata={
                    **fetched.metadata,
                    **metadata,
                    "links": [],
                    "attempts": attempts,
                },
            )
        except (UnsafeUrlError, FetchPolicyError):
            raise
        except Exception as error:
            attempts.append(f"wikipedia_api: {type(error).__name__}: {error}")
            return None

    async def _can_fetch(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
        if origin not in self._robots_cache:
            self._robots_cache[origin] = await self._load_robots(origin)
        parser = self._robots_cache[origin]
        return parser is None or parser.can_fetch("OmniSearch", url)

    async def _load_robots(self, origin: str) -> RobotFileParser | None:
        robots_url = f"{origin}/robots.txt"
        try:
            fetched = await self.http_fetcher.fetch(
                FetchRequest(
                    url=robots_url,
                    mode=FetchMode.HTTP,
                    max_bytes=1024 * 1024,
                )
            )
        except Exception:
            return None
        parser = RobotFileParser()
        parser.set_url(robots_url)
        if fetched.status_code in {401, 403}:
            parser.parse(["User-agent: *", "Disallow: /"])
            return parser
        if fetched.status_code >= 400 or not fetched.raw_html:
            return None
        parser.parse(fetched.raw_html.splitlines())
        return parser

    def _fetch_chain(self, command: AcquisitionRequest):
        yield FetchMode.HTTP, self.http_fetcher
        if command.use_browser_fallback:
            for fetcher in self.browser_fetchers:
                yield FetchMode.CHROME_MANAGED, fetcher
            if self.ego_fallback_enabled and self.ego_fetcher is not None:
                yield FetchMode.EGO_BROWSER, self.ego_fetcher
        if (
            command.use_firecrawl_fallback
            and self.firecrawl_fetcher is not None
            and getattr(self.firecrawl_fetcher, "is_configured", True)
        ):
            yield FetchMode.FIRECRAWL, self.firecrawl_fetcher

    async def _fetch_pdf(self, command: AcquisitionRequest) -> AcquiredDocument:
        fetched = await self.http_fetcher.fetch(
            FetchRequest(
                url=command.url,
                mode=FetchMode.HTTP,
                max_bytes=command.max_bytes,
                timeout_ms=45_000,
            )
        )
        await validate_public_url(str(fetched.final_url))
        if fetched.status_code >= 400:
            raise AcquisitionError(f"HTTP status {fetched.status_code}")
        if fetched.raw_bytes is None:
            raise AcquisitionError("PDF fetcher returned no binary content")
        return self._acquired_pdf(command, fetched, [])

    async def _fetch_office(self, command: AcquisitionRequest) -> AcquiredDocument:
        fetched = await self.http_fetcher.fetch(
            FetchRequest(
                url=command.url,
                mode=FetchMode.HTTP,
                max_bytes=command.max_bytes,
                timeout_ms=45_000,
            )
        )
        await validate_public_url(str(fetched.final_url))
        if fetched.status_code >= 400:
            raise AcquisitionError(f"HTTP status {fetched.status_code}")
        if fetched.raw_bytes is None:
            raise AcquisitionError("Office fetcher returned no binary content")
        office_fmt = self._detect_office_format(
            fetched.content_type,
            fetched.raw_bytes,
            str(fetched.final_url),
        )
        if office_fmt is None:
            raise AcquisitionError("response is not a supported OOXML document")
        return self._acquired_office(command, fetched, office_fmt, [])

    @staticmethod
    def _is_pdf_content(content_type: str | None, content: bytes) -> bool:
        return "application/pdf" in (content_type or "").lower() or content.startswith(
            b"%PDF-"
        )

    @staticmethod
    def _detect_office_format(
        content_type: str | None,
        content: bytes,
        url: str = "",
    ) -> str | None:
        from defusedxml import DefusedXmlException

        from omnisearch.extractors.office import OfficeSecurityError, detect_office_format

        try:
            return detect_office_format(content_type, content, url)
        except (OfficeSecurityError, DefusedXmlException) as error:
            raise FetchPolicyError(f"blocked unsafe OOXML document: {error}") from error

    @staticmethod
    def _acquired_pdf(command, fetched, attempts: list[str]) -> AcquiredDocument:
        text, pages, metadata = extract_pdf(fetched.raw_bytes)
        return AcquiredDocument(
            url=command.url,
            final_url=fetched.final_url,
            content_type=fetched.content_type,
            acquisition_mode="pdf_http",
            text=text,
            pages=pages,
            metadata={**fetched.metadata, **metadata, "attempts": attempts},
        )

    @staticmethod
    def _acquired_office(
        command,
        fetched,
        office_fmt: str,
        attempts: list[str],
    ) -> AcquiredDocument:
        from defusedxml import DefusedXmlException

        from omnisearch.extractors.office import OfficeSecurityError

        try:
            text, pages, metadata = extract_office(fetched.raw_bytes, fmt=office_fmt)
        except (OfficeSecurityError, DefusedXmlException) as error:
            raise FetchPolicyError(f"blocked unsafe OOXML document: {error}") from error
        return AcquiredDocument(
            url=command.url,
            final_url=fetched.final_url,
            content_type=fetched.content_type,
            acquisition_mode=f"office_{office_fmt}_http",
            text=text,
            pages=pages,
            metadata={**fetched.metadata, **metadata, "attempts": attempts},
        )

    @staticmethod
    def _looks_like_pdf(url: str) -> bool:
        return url.lower().split("?", 1)[0].endswith(".pdf")

    @staticmethod
    def _looks_like_office(url: str) -> bool:
        from omnisearch.extractors.office import looks_like_office_url

        return looks_like_office_url(url)
