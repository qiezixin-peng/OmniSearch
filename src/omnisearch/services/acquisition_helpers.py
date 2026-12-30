import json
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from pydantic import Field, HttpUrl

from omnisearch.domain.models import StrictModel
from omnisearch.fetchers import ContentFetcher, FetchMode, FetchPolicyError, FetchRequest
from omnisearch.security import UnsafeUrlError


class AcquisitionRequest(StrictModel):
    url: HttpUrl
    max_bytes: int = Field(default=30 * 1024 * 1024, ge=1024, le=200 * 1024 * 1024)
    min_content_chars: int = Field(default=100, ge=0, le=10000)
    use_browser_fallback: bool = True
    use_keenable_fallback: bool = True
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


async def try_fetch_wikipedia(
    http_fetcher: ContentFetcher,
    command: AcquisitionRequest,
    url: str,
    attempts: list[str],
    url_validator: Callable[[str], Awaitable[None]],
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
        await url_validator(api_url)
        fetched = await http_fetcher.fetch(
            FetchRequest(
                url=api_url,
                mode=FetchMode.HTTP,
                max_bytes=command.max_bytes,
                timeout_ms=12_000,
            )
        )
        await url_validator(str(fetched.final_url))
        if fetched.status_code >= 400:
            raise AcquisitionError(f"HTTP status {fetched.status_code}")
        payload = json.loads(fetched.raw_html or "")
        text, metadata = parse_wikipedia_api_payload(payload)
        if len(text) < command.min_content_chars:
            raise AcquisitionError("extracted Wikipedia content is too short")
        final_url = str(metadata.get("canonical_url") or command.url)
        await url_validator(final_url)
        return AcquiredDocument(
            url=command.url,
            final_url=final_url,
            content_type="application/json",
            acquisition_mode="wikipedia_api",
            text=text,
            metadata={**fetched.metadata, **metadata, "links": [], "attempts": attempts},
        )
    except (UnsafeUrlError, FetchPolicyError):
        raise
    except Exception as error:
        attempts.append(f"wikipedia_api: {type(error).__name__}: {error}")
        return None


async def try_fetch_agent_reach(
    executable: str | None,
    command: AcquisitionRequest,
    url: str,
    attempts: list[str],
    url_validator: Callable[[str], Awaitable[None]],
) -> AcquiredDocument | None:
    if not executable:
        return None
    from omnisearch.providers.api.agent_reach import (
        is_active_agent_reach_url,
        read_with_agent_reach,
    )

    if not is_active_agent_reach_url(url):
        return None
    try:
        item, backend = await read_with_agent_reach(executable, url, timeout_seconds=20.0)
        text = str(item.get("text") or "").strip()
        if len(text) < command.min_content_chars:
            raise AcquisitionError("extracted agent-reach content is too short")
        final_url = str(item.get("url") or "").strip() or url
        await url_validator(final_url)
        return AcquiredDocument(
            url=command.url,
            final_url=final_url,
            content_type="text/markdown",
            acquisition_mode="agent_reach",
            text=text,
            metadata={
                "engine": "agent_reach",
                "agent_reach_backend": backend,
                "title": item.get("title"),
                "author": item.get("author"),
                "published_at": item.get("published_at"),
                "links": [],
                "attempts": attempts,
            },
        )
    except (UnsafeUrlError, FetchPolicyError):
        raise
    except Exception as error:
        attempts.append(f"agent_reach: {type(error).__name__}: {error}")
        return None


async def load_robots_parser(
    http_fetcher: ContentFetcher, origin: str
) -> RobotFileParser | None:
    robots_url = f"{origin}/robots.txt"
    try:
        fetched = await http_fetcher.fetch(
            FetchRequest(url=robots_url, mode=FetchMode.HTTP, max_bytes=1024 * 1024)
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


async def run_batch_keenable_phase(
    keenable: ContentFetcher | None,
    commands: list[AcquisitionRequest],
    docs: list[AcquiredDocument | None],
    errors: list[Exception | None],
    done: list[bool],
    attempts_by_idx: list[list[str]],
    *,
    is_binary_url: Callable[[str], bool],
    process_fetched: Callable[
        [AcquisitionRequest, FetchMode, Any, list[str]], Awaitable[AcquiredDocument]
    ],
) -> None:
    if (
        keenable is None
        or not getattr(keenable, "is_configured", True)
        or not callable(getattr(keenable, "fetch_batch", None))
    ):
        return
    pending_urls: list[str] = []
    url_to_idxs: dict[str, list[int]] = {}
    for i, command in enumerate(commands):
        if done[i] or not command.use_keenable_fallback:
            continue
        url = str(command.url)
        if is_binary_url(url):
            continue
        if url not in url_to_idxs:
            pending_urls.append(url)
        url_to_idxs.setdefault(url, []).append(i)
    if not pending_urls:
        return
    fetched_docs, fetched_errs = await keenable.fetch_batch(pending_urls, timeout_ms=15_000)
    for url in pending_urls:
        for idx in url_to_idxs[url]:
            if url in fetched_errs:
                err = fetched_errs[url]
                if isinstance(err, UnsafeUrlError | FetchPolicyError):
                    errors[idx] = err
                    done[idx] = True
                else:
                    attempts_by_idx[idx].append(f"keenable: {type(err).__name__}: {err}")
                continue
            fd = fetched_docs.get(url)
            if fd is None:
                attempts_by_idx[idx].append("keenable: no result")
                continue
            try:
                docs[idx] = await process_fetched(
                    commands[idx], FetchMode.KEENABLE, fd, attempts_by_idx[idx]
                )
                done[idx] = True
            except (UnsafeUrlError, FetchPolicyError, _TerminalHttpStatusError) as error:
                errors[idx] = error
                done[idx] = True
            except Exception as error:
                attempts_by_idx[idx].append(f"keenable: {type(error).__name__}: {error}")
