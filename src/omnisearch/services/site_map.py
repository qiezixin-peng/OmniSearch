import re
from collections import deque
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

from defusedxml import ElementTree as ET
from pydantic import Field, HttpUrl

from omnisearch.domain.models import StrictModel
from omnisearch.fetchers import ContentFetcher, FetchMode, FetchRequest
from omnisearch.security import UnsafeUrlError, validate_public_url

_TRACKING_PARAMS = frozenset({"fbclid", "gclid", "ref", "source"})
_SITEMAP_DIRECTIVE_RE = re.compile(r"^\s*sitemap:\s*(\S+)\s*$", re.IGNORECASE | re.MULTILINE)
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]+")
_CJK_SEGMENT_RE = re.compile(r"[\u4e00-\u9fff]+")
UrlSource = Literal["seed", "sitemap", "page_link", "firecrawl"]
DiscoveredEntry = tuple[UrlSource, str | None]


class SiteMapRequest(StrictModel):
    seed_url: HttpUrl
    search: str | None = Field(default=None, max_length=500)
    max_urls: int = Field(default=200, ge=1, le=2000)
    include_subdomains: bool = False
    use_sitemap: bool = True
    use_page_links: bool = True
    respect_robots_txt: bool = True
    max_sitemaps: int = Field(default=10, ge=1, le=50)


class MappedUrl(StrictModel):
    url: HttpUrl
    source: Literal["seed", "sitemap", "page_link", "firecrawl"]
    lastmod: str | None = None
    relevance_score: float = Field(default=0.0, ge=0.0, le=1.0)


class SiteMapReport(StrictModel):
    seed_url: HttpUrl
    urls: list[MappedUrl]
    sitemaps_checked: list[str]
    total_discovered: int = Field(ge=0)
    skipped_by_robots: int = Field(default=0, ge=0)
    stopped_reason: str


def _canonicalize_url(raw_url: str) -> str | None:
    try:
        parts = urlsplit(raw_url.strip())
        scheme = parts.scheme.lower()
        if scheme not in {"http", "https"} or not parts.hostname:
            return None
        raw_host = parts.hostname.lower()
        host = f"[{raw_host}]" if ":" in raw_host else raw_host
        port = parts.port
    except ValueError:
        return None
    if (
        port
        and not (scheme == "http" and port == 80)
        and not (scheme == "https" and port == 443)
    ):
        host = f"{host}:{port}"
    query = urlencode(
        [
            (key, value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_PARAMS
        ],
        doseq=True,
    )
    return urlunsplit((scheme, host, parts.path or "/", query, ""))


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _tokenize_search(query: str) -> list[str]:
    lowered = query.lower().strip()
    tokens: list[str] = []
    tokens.extend(_ASCII_TOKEN_RE.findall(lowered))
    for seg in _CJK_SEGMENT_RE.findall(lowered):
        tokens.append(seg)
        if len(seg) > 2:
            tokens.extend(seg[i : i + 2] for i in range(len(seg) - 1))
    return list(dict.fromkeys(tokens))


def _score_url(url: str, search: str | None) -> float:
    if not search or not search.strip():
        return 0.0
    tokens = _tokenize_search(search)
    if not tokens:
        return 0.0
    parts = urlsplit(url)
    target = f"{parts.path} {parts.query}".lower()
    target_tokens = set(_ASCII_TOKEN_RE.findall(target))
    matched = 0
    for token in tokens:
        if token.isascii():
            if token in target_tokens or (len(token) >= 3 and token in target):
                matched += 1
        elif token in target:
            matched += 1
    score = matched / len(tokens)
    phrase = search.strip().lower()
    if len(phrase) >= 3 and phrase in target:
        score = min(1.0, score + 0.25)
    return round(min(1.0, max(0.0, score)), 4)


class SiteMapper:
    """Fast site URL discovery combining robots.txt, XML sitemaps, and page links."""

    def __init__(
        self,
        http_fetcher: ContentFetcher,
        firecrawl_fetcher: Any | None = None,
    ) -> None:
        self.http_fetcher = http_fetcher
        self.firecrawl_fetcher = firecrawl_fetcher

    async def map(self, command: SiteMapRequest) -> SiteMapReport:
        seed = _canonicalize_url(str(command.seed_url)) or str(command.seed_url)
        await validate_public_url(seed)

        parts = urlsplit(seed)
        seed_host = (parts.hostname or "").lower()
        origin = urlunsplit((parts.scheme, parts.netloc, "", "", ""))

        robots_parser, declared_sitemaps = await self._load_robots(origin)

        discovered: dict[str, DiscoveredEntry] = {}
        self._record(discovered, seed, "seed", None, seed_host, command.include_subdomains)

        sitemaps_checked: list[str] = []
        if command.use_sitemap:
            initial_sitemaps = declared_sitemaps or [f"{origin}/sitemap.xml"]
            await self._collect_sitemaps(
                initial_sitemaps,
                discovered,
                sitemaps_checked,
                seed_host,
                command,
            )

        if command.use_page_links:
            await self._collect_page_links(
                seed,
                discovered,
                seed_host,
                command.include_subdomains,
            )

        if (
            len(discovered) <= 1
            and self.firecrawl_fetcher is not None
            and getattr(self.firecrawl_fetcher, "is_configured", False)
            and callable(getattr(self.firecrawl_fetcher, "map_urls", None))
        ):
            try:
                fc_urls = await self.firecrawl_fetcher.map_urls(
                    seed,
                    search=command.search,
                    limit=command.max_urls,
                    include_subdomains=command.include_subdomains,
                )
                for candidate in fc_urls:
                    self._record(
                        discovered,
                        candidate,
                        "firecrawl",
                        None,
                        seed_host,
                        command.include_subdomains,
                    )
            except UnsafeUrlError:
                raise
            except Exception:
                pass

        skipped_by_robots = 0
        candidates: list[tuple[int, MappedUrl]] = []
        for idx, (candidate_url, (source, lastmod)) in enumerate(discovered.items()):
            if (
                command.respect_robots_txt
                and robots_parser is not None
                and not robots_parser.can_fetch("OmniSearch", candidate_url)
            ):
                skipped_by_robots += 1
                continue
            candidates.append(
                (
                    idx,
                    MappedUrl(
                        url=candidate_url,
                        source=source,
                        lastmod=lastmod,
                        relevance_score=_score_url(candidate_url, command.search),
                    ),
                )
            )

        if command.search and command.search.strip():
            candidates.sort(key=lambda pair: (-pair[1].relevance_score, pair[0]))

        ordered = [item for _, item in candidates]
        stopped_reason = (
            "max_urls" if len(ordered) > command.max_urls else "exhausted"
        )
        return SiteMapReport(
            seed_url=command.seed_url,
            urls=ordered[: command.max_urls],
            sitemaps_checked=sitemaps_checked,
            total_discovered=len(discovered),
            skipped_by_robots=skipped_by_robots,
            stopped_reason=stopped_reason,
        )

    async def _load_robots(self, origin: str) -> tuple[RobotFileParser | None, list[str]]:
        robots_url = f"{origin}/robots.txt"
        try:
            await validate_public_url(robots_url)
            fetched = await self.http_fetcher.fetch(
                FetchRequest(
                    url=robots_url,
                    mode=FetchMode.HTTP,
                    max_bytes=1024 * 1024,
                    timeout_ms=10_000,
                )
            )
            await validate_public_url(str(fetched.final_url))
        except UnsafeUrlError:
            raise
        except Exception:
            return None, []

        parser = RobotFileParser()
        parser.set_url(robots_url)
        if fetched.status_code in {401, 403}:
            parser.parse(["User-agent: *", "Disallow: /"])
            return parser, []
        if fetched.status_code >= 400 or not fetched.raw_html:
            return None, []
        parser.parse(fetched.raw_html.splitlines())
        sitemaps = [
            match.group(1).strip()
            for match in _SITEMAP_DIRECTIVE_RE.finditer(fetched.raw_html)
            if match.group(1).strip()
        ]
        return parser, list(dict.fromkeys(sitemaps))

    async def _collect_sitemaps(
        self,
        initial_urls: list[str],
        discovered: dict[str, DiscoveredEntry],
        sitemaps_checked: list[str],
        seed_host: str,
        command: SiteMapRequest,
    ) -> None:
        queue: deque[str] = deque(initial_urls)
        seen_sitemaps: set[str] = set()
        while queue and len(sitemaps_checked) < command.max_sitemaps:
            sitemap_url = queue.popleft()
            if sitemap_url in seen_sitemaps:
                continue
            seen_sitemaps.add(sitemap_url)
            try:
                await validate_public_url(sitemap_url)
                fetched = await self.http_fetcher.fetch(
                    FetchRequest(
                        url=sitemap_url,
                        mode=FetchMode.HTTP,
                        max_bytes=5 * 1024 * 1024,
                        timeout_ms=12_000,
                    )
                )
                await validate_public_url(str(fetched.final_url))
            except UnsafeUrlError:
                raise
            except Exception:
                continue
            sitemaps_checked.append(sitemap_url)
            if fetched.status_code >= 400 or not fetched.raw_html:
                continue
            try:
                root = ET.fromstring(fetched.raw_html.encode("utf-8"))
            except Exception:
                continue
            root_name = _local_name(root.tag).lower()
            if root_name == "sitemapindex":
                for child in root:
                    if _local_name(child.tag).lower() != "sitemap":
                        continue
                    loc = self._child_text(child, "loc")
                    if loc and loc not in seen_sitemaps:
                        queue.append(loc)
            elif root_name == "urlset":
                for child in root:
                    if _local_name(child.tag).lower() != "url":
                        continue
                    loc = self._child_text(child, "loc")
                    if not loc:
                        continue
                    lastmod = self._child_text(child, "lastmod")
                    self._record(
                        discovered,
                        loc,
                        "sitemap",
                        lastmod,
                        seed_host,
                        command.include_subdomains,
                    )

    async def _collect_page_links(
        self,
        seed: str,
        discovered: dict[str, DiscoveredEntry],
        seed_host: str,
        include_subdomains: bool,
    ) -> None:
        try:
            fetched = await self.http_fetcher.fetch(
                FetchRequest(
                    url=seed,
                    mode=FetchMode.HTTP,
                    max_bytes=5 * 1024 * 1024,
                    timeout_ms=12_000,
                )
            )
            await validate_public_url(str(fetched.final_url))
        except UnsafeUrlError:
            raise
        except Exception:
            return
        if fetched.status_code >= 400 or not fetched.raw_html:
            return
        from omnisearch.extractors.html import extract_links

        for link in extract_links(fetched.raw_html, str(fetched.final_url), limit=1000):
            self._record(discovered, link, "page_link", None, seed_host, include_subdomains)

    @staticmethod
    def _child_text(node: Any, child_local_name: str) -> str | None:
        for child in node:
            if _local_name(child.tag).lower() == child_local_name and child.text:
                value = child.text.strip()
                if value:
                    return value
        return None

    @staticmethod
    def _host_allowed(url: str, seed_host: str, include_subdomains: bool) -> bool:
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError:
            return False
        if not host:
            return False
        if host == seed_host:
            return True
        return include_subdomains and host.endswith(f".{seed_host}")

    @classmethod
    def _record(
        cls,
        discovered: dict[str, DiscoveredEntry],
        raw_url: str,
        source: Literal["seed", "sitemap", "page_link", "firecrawl"],
        lastmod: str | None,
        seed_host: str,
        include_subdomains: bool,
    ) -> None:
        canonical = _canonicalize_url(raw_url)
        if canonical is None or not cls._host_allowed(canonical, seed_host, include_subdomains):
            return
        existing = discovered.get(canonical)
        if existing is None:
            discovered[canonical] = (source, lastmod)
        elif existing[1] is None and lastmod is not None:
            discovered[canonical] = (existing[0], lastmod)
