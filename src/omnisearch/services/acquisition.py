import asyncio
import hashlib
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

from omnisearch.fetchers import ContentFetcher, FetchMode, FetchPolicyError, FetchRequest
from omnisearch.observability import documents_fetched, tracer
from omnisearch.security import UnsafeUrlError, validate_public_url
from omnisearch.services.acquisition_helpers import (
    _TERMINAL_HTTP_STATUS_CODES,
    AcquiredDocument,
    AcquisitionError,
    AcquisitionRequest,
    _is_garbage_interstitial,
    _TerminalHttpStatusError,
    load_robots_parser,
    run_batch_keenable_phase,
    try_fetch_agent_reach,
    try_fetch_wikipedia,
)

__all__ = [
    "AcquiredDocument",
    "AcquisitionError",
    "AcquisitionRequest",
    "DocumentAcquisitionService",
    "_is_garbage_interstitial",
    "extract_office",
    "extract_pdf",
]


def extract_pdf(content: bytes):
    """Lazy compatibility boundary so service startup does not import PyMuPDF."""
    from omnisearch.extractors.pdf import extract_pdf as parse_pdf

    return parse_pdf(content)


def extract_office(content: bytes, fmt: str | None = None):
    """Lazy boundary for OOXML office extraction."""
    from omnisearch.extractors.office import extract_office as parse_office

    return parse_office(content, fmt=fmt)


class DocumentAcquisitionService:
    def __init__(
        self,
        http_fetcher: ContentFetcher,
        chrome_fetcher: ContentFetcher,
        ego_fetcher: ContentFetcher | None,
        chrome_profile_root: Path,
        browser_fallback_fetchers: tuple[ContentFetcher, ...] = (),
        keenable_fetcher: ContentFetcher | None = None,
        *,
        ego_fallback_enabled: bool = True,
        agent_reach_executable: str | None = None,
    ) -> None:
        self.http_fetcher = http_fetcher
        self.chrome_fetcher = chrome_fetcher
        self.browser_fetchers = (chrome_fetcher, *browser_fallback_fetchers)
        self.ego_fetcher = ego_fetcher
        self.ego_fallback_enabled = ego_fallback_enabled and ego_fetcher is not None
        self.chrome_profile_root = chrome_profile_root
        self.keenable_fetcher = keenable_fetcher
        self.agent_reach_executable = agent_reach_executable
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
        wikipedia_doc = await try_fetch_wikipedia(
            self.http_fetcher, command, url, attempts, validate_public_url
        )
        if wikipedia_doc is not None:
            return wikipedia_doc

        agent_reach_doc = await try_fetch_agent_reach(
            self.agent_reach_executable, command, url, attempts, validate_public_url
        )
        if agent_reach_doc is not None:
            return agent_reach_doc

        for mode, fetcher in self._fetch_chain(command):
            try:
                profile = self._profile_for_mode(url, mode)
                fetched = await fetcher.fetch(
                    FetchRequest(
                        url=command.url,
                        mode=mode,
                        max_bytes=command.max_bytes,
                        chrome_user_data_dir=profile,
                        solve_cloudflare=command.solve_cloudflare,
                        network_idle=mode is not FetchMode.HTTP,
                        pierce_shadow=mode is not FetchMode.HTTP,
                        timeout_ms=12_000 if mode is FetchMode.HTTP else 15_000,
                    )
                )
                return await self._process_fetched_doc(command, mode, fetched, attempts)
            except (UnsafeUrlError, FetchPolicyError, _TerminalHttpStatusError):
                raise
            except Exception as error:
                attempts.append(f"{mode.value}: {type(error).__name__}: {error}")
        raise AcquisitionError("all acquisition modes failed; " + " | ".join(attempts))

    async def fetch_batch(
        self, commands: list[AcquisitionRequest]
    ) -> list[tuple[AcquiredDocument | None, Exception | None]]:
        n = len(commands)
        docs: list[AcquiredDocument | None] = [None] * n
        errors: list[Exception | None] = [None] * n
        done = [False] * n
        attempts_by_idx: list[list[str]] = [[] for _ in range(n)]
        semaphore = asyncio.Semaphore(4)

        async def run_phase1(idx: int) -> None:
            command = commands[idx]
            url = str(command.url)
            async with semaphore:
                try:
                    await validate_public_url(url)
                    if command.respect_robots_txt and not await self._can_fetch(url):
                        raise FetchPolicyError(
                            f"robots.txt disallows OmniSearch from fetching {url}"
                        )
                    if self._looks_like_pdf(url):
                        docs[idx] = await self._fetch_pdf(command)
                        done[idx] = True
                        return
                    if self._looks_like_office(url):
                        docs[idx] = await self._fetch_office(command)
                        done[idx] = True
                        return
                    attempts = attempts_by_idx[idx]
                    wiki_doc = await try_fetch_wikipedia(
                        self.http_fetcher, command, url, attempts, validate_public_url
                    )
                    if wiki_doc is not None:
                        docs[idx] = wiki_doc
                        done[idx] = True
                        return
                    ar_doc = await try_fetch_agent_reach(
                        self.agent_reach_executable, command, url, attempts, validate_public_url
                    )
                    if ar_doc is not None:
                        docs[idx] = ar_doc
                        done[idx] = True
                        return
                    fetched = await self.http_fetcher.fetch(
                        FetchRequest(
                            url=command.url,
                            mode=FetchMode.HTTP,
                            max_bytes=command.max_bytes,
                            timeout_ms=12_000,
                        )
                    )
                    docs[idx] = await self._process_fetched_doc(
                        command, FetchMode.HTTP, fetched, attempts
                    )
                    done[idx] = True
                except (UnsafeUrlError, FetchPolicyError, _TerminalHttpStatusError) as error:
                    errors[idx] = error
                    done[idx] = True
                except Exception as error:
                    attempts_by_idx[idx].append(f"http: {type(error).__name__}: {error}")

        await asyncio.gather(*(run_phase1(i) for i in range(n)))
        await run_batch_keenable_phase(
            self.keenable_fetcher,
            commands,
            docs,
            errors,
            done,
            attempts_by_idx,
            is_binary_url=lambda u: self._looks_like_pdf(u) or self._looks_like_office(u),
            process_fetched=self._process_fetched_doc,
        )

        async def run_phase3(idx: int) -> None:
            command = commands[idx]
            attempts = attempts_by_idx[idx]
            if not command.use_browser_fallback:
                errors[idx] = AcquisitionError(
                    "all acquisition modes failed; " + " | ".join(attempts)
                )
                return
            async with semaphore:
                url = str(command.url)
                for mode, fetcher in self._browser_chain():
                    try:
                        fetched = await fetcher.fetch(
                            FetchRequest(
                                url=command.url,
                                mode=mode,
                                max_bytes=command.max_bytes,
                                chrome_user_data_dir=self._profile_for_mode(url, mode),
                                solve_cloudflare=command.solve_cloudflare,
                                network_idle=True,
                                pierce_shadow=True,
                                timeout_ms=15_000,
                            )
                        )
                        docs[idx] = await self._process_fetched_doc(
                            command, mode, fetched, attempts
                        )
                        return
                    except (UnsafeUrlError, FetchPolicyError, _TerminalHttpStatusError) as error:
                        errors[idx] = error
                        return
                    except Exception as error:
                        attempts.append(f"{mode.value}: {type(error).__name__}: {error}")
                errors[idx] = AcquisitionError(
                    "all acquisition modes failed; " + " | ".join(attempts)
                )

        await asyncio.gather(*(run_phase3(i) for i in range(n) if not done[i]))
        return list(zip(docs, errors, strict=True))

    async def _process_fetched_doc(
        self, command: AcquisitionRequest, mode: FetchMode, fetched, attempts: list[str]
    ) -> AcquiredDocument:
        await validate_public_url(str(fetched.final_url))
        if fetched.status_code in _TERMINAL_HTTP_STATUS_CODES:
            raise _TerminalHttpStatusError(f"HTTP status {fetched.status_code}")
        if fetched.status_code >= 400:
            raise AcquisitionError(f"HTTP status {fetched.status_code}")
        if fetched.raw_bytes is not None:
            if self._is_pdf_content(fetched.content_type, fetched.raw_bytes):
                return self._acquired_pdf(command, fetched, attempts)
            office_fmt = self._detect_office_format(
                fetched.content_type, fetched.raw_bytes, str(fetched.final_url)
            )
            if office_fmt is not None:
                return self._acquired_office(command, fetched, office_fmt, attempts)
        from omnisearch.extractors.html import extract_html, extract_links

        if fetched.mode is FetchMode.KEENABLE and fetched.markdown.strip():
            text = fetched.markdown.strip()
            metadata = {
                "title": fetched.metadata.get("title"),
                "extraction_strategy": "keenable_markdown",
            }
            links: list[str] = []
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
                "extracted content is an anti-bot challenge, login wall, or unrendered shell"
            )
        if len(text) < command.min_content_chars:
            raise AcquisitionError("extracted content is too short")
        return AcquiredDocument(
            url=command.url,
            final_url=fetched.final_url,
            content_type=fetched.content_type,
            acquisition_mode=mode.value,
            text=text,
            metadata={**fetched.metadata, **metadata, "links": links, "attempts": attempts},
        )

    def _profile_for_mode(self, url: str, mode: FetchMode) -> str | None:
        if mode is not FetchMode.CHROME_MANAGED:
            return None
        host = (urlsplit(url).hostname or "default").lower()
        digest = hashlib.sha256(host.encode("utf-8")).hexdigest()[:16]
        return str(self.chrome_profile_root / digest)

    async def _can_fetch(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
        if origin not in self._robots_cache:
            self._robots_cache[origin] = await load_robots_parser(self.http_fetcher, origin)
        parser = self._robots_cache[origin]
        return parser is None or parser.can_fetch("OmniSearch", url)

    def _browser_chain(self):
        for fetcher in self.browser_fetchers:
            yield FetchMode.CHROME_MANAGED, fetcher
        if self.ego_fallback_enabled and self.ego_fetcher is not None:
            yield FetchMode.EGO_BROWSER, self.ego_fetcher

    def _fetch_chain(self, command: AcquisitionRequest):
        yield FetchMode.HTTP, self.http_fetcher
        if (
            command.use_keenable_fallback
            and self.keenable_fetcher is not None
            and getattr(self.keenable_fetcher, "is_configured", True)
        ):
            yield FetchMode.KEENABLE, self.keenable_fetcher
        if command.use_browser_fallback:
            yield from self._browser_chain()

    async def _fetch_pdf(self, command: AcquisitionRequest) -> AcquiredDocument:
        fetched = await self.http_fetcher.fetch(
            FetchRequest(
                url=command.url, mode=FetchMode.HTTP, max_bytes=command.max_bytes, timeout_ms=45_000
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
                url=command.url, mode=FetchMode.HTTP, max_bytes=command.max_bytes, timeout_ms=45_000
            )
        )
        await validate_public_url(str(fetched.final_url))
        if fetched.status_code >= 400:
            raise AcquisitionError(f"HTTP status {fetched.status_code}")
        if fetched.raw_bytes is None:
            raise AcquisitionError("Office fetcher returned no binary content")
        office_fmt = self._detect_office_format(
            fetched.content_type, fetched.raw_bytes, str(fetched.final_url)
        )
        if office_fmt is None:
            raise AcquisitionError("response is not a supported OOXML document")
        return self._acquired_office(command, fetched, office_fmt, [])

    @staticmethod
    def _is_pdf_content(content_type: str | None, content: bytes) -> bool:
        return "application/pdf" in (content_type or "").lower() or content.startswith(b"%PDF-")

    @staticmethod
    def _detect_office_format(
        content_type: str | None, content: bytes, url: str = ""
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
        command, fetched, office_fmt: str, attempts: list[str]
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
