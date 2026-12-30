import asyncio
import hashlib
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from pydantic import Field

from omnisearch.core.query.heuristic import HeuristicQueryAnalyzer
from omnisearch.domain.enums import Channel, SourceCategory
from omnisearch.domain.models import SearchResult, StrictModel
from omnisearch.providers.base import ProviderAdapter

NATIVE_SOURCE_HOSTS: dict[str, tuple[str, ...]] = {
    "github": ("github.com",),
    "gitlab": ("gitlab.com",),
    "arxiv": ("arxiv.org",),
    "wikipedia": ("wikipedia.org",),
    "mdn": ("developer.mozilla.org",),
    "huggingface": ("huggingface.co",),
    "hacker_news": ("news.ycombinator.com",),
    "stack_exchange": ("stackoverflow.com", "stackexchange.com"),
    "reddit": ("reddit.com",),
    "youtube": ("youtube.com", "youtu.be"),
    "x": ("x.com", "twitter.com"),
    "bluesky": ("bsky.app",),
    "bilibili": ("bilibili.com", "b23.tv"),
    "v2ex": ("v2ex.com",),
    "xiaohongshu": ("xiaohongshu.com", "xhslink.com"),
    "xueqiu": ("xueqiu.com",),
}

_SITE_TOKEN_RE = re.compile(r"(^|[\s(\"'\[<])site:([^\s\"')\]>]+)", re.IGNORECASE)
_HOST_RE = re.compile(r"^[a-z0-9.-]+\.[a-z]{2,}$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$", re.IGNORECASE)
_REPO_NATIVE_SOURCES = frozenset({"github", "gitlab", "huggingface"})
_REPO_STRUCTURAL_SEGMENTS = frozenset({
    "blob", "tree", "issues", "pull", "pulls", "commits",
    "releases", "discussions", "main", "master", "head",
})
_STRUCTURAL_PATH_SEGMENTS = frozenset({
    "abs", "pdf", "html", "wiki", "docs", "web", "en-us", "zh-cn",
    "questions", "tagged", "r", "comments", "watch", "orgs", "topics", "search",
})


def _normalize_host(raw: str) -> str | None:
    cleaned = raw.strip().strip("\"'()[]<>.,;:")
    cleaned = re.sub(r"^https?://", "", cleaned, flags=re.IGNORECASE)
    host = re.split(r"[/?#]", cleaned, maxsplit=1)[0].split(":", maxsplit=1)[0]
    host = host.lower().lstrip("*.").rstrip(".")
    return host if _HOST_RE.match(host) else None


def extract_site_hosts(query: str, domain: str | None = None) -> list[str]:
    candidates = [target for _prefix, target in _SITE_TOKEN_RE.findall(query)]
    if domain:
        candidates.append(domain)
    hosts: list[str] = []
    for raw in candidates:
        host = _normalize_host(raw)
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def select_default_sources(
    query: str, configured_sources: set[str] | None = None, *, domain: str | None = None
) -> list[str]:
    site_hosts = extract_site_hosts(query, domain)
    if site_hosts:
        native_matches = [
            source_id
            for source_id, hosts in NATIVE_SOURCE_HOSTS.items()
            if any(h == nh or h.endswith(f".{nh}") for h in site_hosts for nh in hosts)
        ]
        chosen = list(dict.fromkeys([*native_matches, "keenable", "google", "duckduckgo"]))
    else:
        chosen = ["keenable", "google", "duckduckgo"]
        analyzer = HeuristicQueryAnalyzer()
        cats = analyzer.categories(query)
        if analyzer.needs_code_sources(query) or SourceCategory.CODE in cats:
            chosen.append("github")
        if analyzer.needs_academic_sources(query):
            chosen.extend(["openalex", "crossref", "arxiv"])
    if configured_sources:
        filtered = [source_id for source_id in chosen if source_id in configured_sources]
        return filtered or sorted(configured_sources)
    return chosen


def _format_repo_segments(segments: list[str], source_id: str) -> str:
    if (
        source_id == "huggingface"
        and len(segments) >= 3
        and segments[0].casefold() in {"datasets", "spaces"}
    ):
        head = f"{segments[1]}/{segments[2]}"
        tail = segments[3:]
    elif len(segments) >= 2 and segments[0].casefold() not in {"orgs", "topics", "search"}:
        head = f"{segments[0]}/{segments[1]}"
        tail = segments[2:]
    else:
        filtered = [s for s in segments if s.casefold() not in _STRUCTURAL_PATH_SEGMENTS]
        return " ".join(filtered or segments)
    kept_tail = [
        seg
        for seg in tail
        if seg.casefold() not in _REPO_STRUCTURAL_SEGMENTS and not _COMMIT_SHA_RE.match(seg)
    ]
    return " ".join([head, *kept_tail])


def rewrite_query_for_native_source(query: str, source_id: str) -> str:
    if "site:" not in query.casefold():
        return query
    native_hosts = NATIVE_SOURCE_HOSTS.get(source_id, ())

    def _replace(match: re.Match[str]) -> str:
        prefix, raw_target = match.group(1), match.group(2)
        cleaned = raw_target.strip().strip("\"'()[]<>.,;:")
        cleaned = re.sub(r"^https?://", "", cleaned, flags=re.IGNORECASE)
        host_and_path = cleaned.split("?", 1)[0].split("#", 1)[0].rstrip("/")
        raw_host, _, raw_path = host_and_path.partition("/")
        host = _normalize_host(raw_host)
        if not host or not any(host == nh or host.endswith(f".{nh}") for nh in native_hosts):
            return prefix
        segments = [unquote(seg).strip() for seg in raw_path.split("/") if seg.strip()]
        segments = [
            re.sub(r"\.(?:git|pdf|html?)$", "", seg, flags=re.IGNORECASE) for seg in segments
        ]
        segments = [seg for seg in segments if seg]
        if not segments:
            return prefix
        if source_id in _REPO_NATIVE_SOURCES:
            replacement = _format_repo_segments(segments, source_id)
        else:
            filtered = [s for s in segments if s.casefold() not in _STRUCTURAL_PATH_SEGMENTS]
            replacement = " ".join(filtered or segments)
        return f"{prefix}{replacement}" if replacement else prefix

    collapsed = " ".join(_SITE_TOKEN_RE.sub(_replace, query).split())
    if collapsed:
        return collapsed
    for host in extract_site_hosts(query):
        parts = host.split(".")
        if len(parts) >= 2:
            return parts[-2]
    return query.strip()


@dataclass
class _SourceState:
    consecutive_failures: int = 0
    open_until: float = 0.0
    next_allowed_at: float = 0.0
    last_failure_code: str | None = None
    last_error: str | None = None
    last_success_at: datetime | None = None
    last_failure_at: datetime | None = None


@dataclass
class _CacheEntry:
    expires_at: float
    records: list[SearchResult]
    failure: "SourceFailure | None" = None


class QuickSearchCommand(StrictModel):
    query: str = Field(min_length=1, max_length=2000)
    sources: list[str] = Field(default_factory=lambda: ["github", "arxiv", "crossref", "openalex"])
    language: str | None = None
    max_results_per_source: int = Field(default=10, ge=1, le=100)
    domain: str | None = None
    strict_wait: bool = Field(default=False, exclude=True)


class SourceFailure(StrictModel):
    source_id: str
    adapter_id: str
    code: str
    message: str
    retryable: bool = False


class MergedSearchResult(StrictModel):
    canonical_key: str
    primary: SearchResult
    occurrences: list[SearchResult]


class QuickSearchResponse(StrictModel):
    query: str
    results: list[MergedSearchResult]
    failures: list[SourceFailure]


class SourceHealth(StrictModel):
    source_id: str
    adapter_id: str
    configured: bool
    healthy: bool
    status: str
    circuit_open: bool = False
    consecutive_failures: int = 0
    last_failure_code: str | None = None
    last_error: str | None = None
    last_success_at: datetime | None = None
    last_failure_at: datetime | None = None


def canonical_key(record: SearchResult) -> str:
    identifiers = record.external_identifiers
    for name in ("doi", "arxiv", "github_repo_id", "openalex", "patent"):
        value = identifiers.get(name)
        if value:
            if name == "arxiv":
                value = re.sub(r"v\d+$", "", value, flags=re.IGNORECASE)
            return f"{name}:{value.lower()}"
    parts = urlsplit(str(record.url))
    host = parts.netloc.lower().removeprefix("www.")
    if host == "arxiv.org":
        match = re.match(
            r"/(?:abs|pdf)/((?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7}))",
            parts.path,
            flags=re.IGNORECASE,
        )
        if match:
            return f"arxiv:{match.group(1).lower()}"
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_")
        and key.lower() not in {"fbclid", "gclid", "ref", "source"}
    ]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, urlencode(query), ""))


def merge_records(records: list[SearchResult]) -> list[MergedSearchResult]:
    """Merge provider or Agent-supplied discoveries without losing provenance."""
    buckets: dict[str, list[SearchResult]] = {}
    order: list[str] = []
    for record in records:
        key = canonical_key(record)
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(record)
    return [
        MergedSearchResult(canonical_key=k, primary=buckets[k][0], occurrences=buckets[k])
        for k in order
    ]


def build_fallback_failure(
    records: list[SearchResult], adapter: ProviderAdapter
) -> SourceFailure | None:
    reasons: list[str] = []
    for record in records:
        payload = record.raw_payload
        if api_reason := payload.get("api_fallback_reason"):
            reasons.append(f"API fallback reason: {api_reason}")
        if payload.get("fallback_used"):
            failed_attempts = [str(item) for item in payload.get("failed_attempts", [])]
            reasons.extend(failed_attempts)
            if not failed_attempts:
                fallback_path = payload.get("fallback_path", "fallback")
                failure_code = (
                    payload.get("scholar_failure_code") or payload.get("api_failure_code")
                    or payload.get("live_failure_code") or "PRIMARY_UNAVAILABLE"
                )
                reasons.append(f"{fallback_path}: {failure_code}")
    unique = list(dict.fromkeys(reasons))
    if not unique:
        return None
    return SourceFailure(
        source_id=adapter.capabilities.source_id, adapter_id=adapter.capabilities.adapter_id,
        code="FALLBACK_USED",
        message="primary path failed before recovery: " + "; ".join(unique[:10]),
        retryable=True,
    )


def record_search_attempt(
    recorder: Callable[[dict[str, Any]], None] | None,
    *,
    source_id: str,
    adapter_id: str,
    channel: str,
    outcome: str,
    command: QuickSearchCommand,
    code: str | None = None,
    message: str | None = None,
    retryable: bool = False,
    latency_ms: int = 0,
    result_count: int = 0,
) -> None:
    if recorder is None:
        return
    query_hash = hashlib.sha256(command.query.encode("utf-8")).hexdigest()
    try:
        recorder({
            "occurred_at": datetime.now(UTC), "source_id": source_id, "adapter_id": adapter_id,
            "channel": channel, "outcome": outcome, "code": code,
            "message": message[:4000] if message else None, "retryable": retryable,
            "latency_ms": max(0, latency_ms), "result_count": max(0, result_count),
            "query_hash": query_hash, "query_language": command.language, "process_id": os.getpid(),
        })
    except Exception:
        return


def record_source_failure(
    state: _SourceState,
    adapter: ProviderAdapter,
    *,
    is_browser: bool,
    code: str,
    retryable: bool,
    message: str | None = None,
) -> None:
    state.consecutive_failures += 1
    state.last_failure_code = code
    state.last_error = message
    state.last_failure_at = datetime.now(UTC)
    if is_browser:
        return
    immediate = code in {"RATE_LIMITED", "ACCESS_DENIED", "NOT_CONFIGURED"}
    transient_network = code in {"NETWORK_ERROR", "TIMEOUT"} and retryable
    threshold = 4 if transient_network else 2
    if immediate or not retryable or state.consecutive_failures >= threshold:
        if code == "ACCESS_DENIED":
            cooldown = float(getattr(adapter, "access_denied_cooldown_seconds", 300.0))
        elif code == "RATE_LIMITED":
            cooldown = float(getattr(adapter, "rate_limit_cooldown_seconds", 60.0))
        elif code == "NOT_CONFIGURED":
            cooldown = 300.0
        elif transient_network:
            cooldown = 30.0
        else:
            cooldown = 60.0
        state.open_until = monotonic() + cooldown


def seed_health_states(
    adapters: dict[str, ProviderAdapter],
    states: dict[str, _SourceState],
    report: dict[str, Any],
    *,
    cooldown_seconds: float,
    minimum_failures: int,
) -> None:
    failure_codes: dict[str, str] = {}
    for item in report.get("failure_summary", []):
        failure_codes.setdefault(item["source_id"], item["code"])
    for item in report.get("sources", []):
        source_id = item["source_id"]
        adapter = adapters.get(source_id)
        if adapter is None:
            continue
        failures = int(item.get("failed_attempts", 0))
        completions = int(item.get("successes", 0)) + int(item.get("recovered_attempts", 0))
        if adapter.capabilities.channel is Channel.BROWSER:
            continue
        if source_id not in states or failures < minimum_failures or completions:
            continue
        state = states[source_id]
        state.consecutive_failures = failures
        state.open_until = max(state.open_until, monotonic() + cooldown_seconds)
        state.last_failure_code = failure_codes.get(source_id, "PERSISTENT_FAILURE")
        state.last_error = "paused from durable provider diagnostics"


async def inspect_source_health(
    adapter: ProviderAdapter, state: _SourceState, *, configured: bool
) -> SourceHealth:
    circuit_open = state.open_until > monotonic()
    check_ok = False
    if configured and not circuit_open:
        try:
            async with asyncio.timeout(5):
                check_ok = await adapter.healthcheck()
        except Exception:
            check_ok = False
    healthy = configured and not circuit_open and check_ok
    status = (
        "not_configured" if not configured
        else "circuit_open" if circuit_open
        else "degraded" if state.consecutive_failures
        else "healthy" if healthy
        else "unreachable"
    )
    return SourceHealth(
        source_id=adapter.capabilities.source_id, adapter_id=adapter.capabilities.adapter_id,
        configured=configured, healthy=healthy, status=status, circuit_open=circuit_open,
        consecutive_failures=state.consecutive_failures, last_failure_code=state.last_failure_code,
        last_error=state.last_error, last_success_at=state.last_success_at,
        last_failure_at=state.last_failure_at,
    )


def recover_from_stale_cache(
    loader: Callable[[str, QuickSearchCommand], list[SearchResult]] | None,
    recorder: Callable[[dict[str, Any]], None] | None,
    *,
    source_id: str,
    command: QuickSearchCommand,
    adapter: ProviderAdapter,
    failure: SourceFailure,
) -> tuple[list[SearchResult], SourceFailure]:
    if loader is None:
        return [], failure
    try:
        records = loader(source_id, command)
    except Exception:
        records = []
    if not records:
        return [], failure
    for record in records:
        record.raw_payload = {
            **record.raw_payload,
            "stale_cache_used": True,
            "live_failure_code": failure.code,
            "live_failure_message": failure.message,
        }
    recovered = SourceFailure(
        source_id=source_id, adapter_id=adapter.capabilities.adapter_id, code="STALE_CACHE_USED",
        message=(
            f"live path failed ({failure.code}); reused recent persisted results "
            "for the exact query and source"
        ),
        retryable=True,
    )
    record_search_attempt(
        recorder, source_id=source_id, adapter_id=adapter.capabilities.adapter_id,
        channel=adapter.capabilities.channel.value, outcome="recovered", command=command,
        code=recovered.code, message=recovered.message, retryable=True, result_count=len(records),
    )
    return records, recovered
