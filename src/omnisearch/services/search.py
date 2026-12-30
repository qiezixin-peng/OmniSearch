import asyncio
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from time import monotonic
from typing import Any
from uuid import uuid4

from omnisearch.domain.enums import Channel
from omnisearch.domain.models import SearchRequest, SearchResult
from omnisearch.observability import search_failures, search_requests, tracer
from omnisearch.providers.aliases import normalize_source_ids
from omnisearch.providers.base import ProviderAdapter, ProviderError
from omnisearch.services.search_models import (
    NATIVE_SOURCE_HOSTS,
    MergedSearchResult,
    QuickSearchCommand,
    QuickSearchResponse,
    SourceFailure,
    SourceHealth,
    _CacheEntry,
    _SourceState,
    build_fallback_failure,
    canonical_key,
    extract_site_hosts,
    inspect_source_health,
    merge_records,
    record_search_attempt,
    record_source_failure,
    recover_from_stale_cache,
    rewrite_query_for_native_source,
    seed_health_states,
    select_default_sources,
)

__all__ = [
    "NATIVE_SOURCE_HOSTS",
    "MergedSearchResult",
    "MultiSourceSearchService",
    "QuickSearchCommand",
    "QuickSearchResponse",
    "SourceFailure",
    "SourceHealth",
    "extract_site_hosts",
    "rewrite_query_for_native_source",
    "select_default_sources",
]


class MultiSourceSearchService:
    def __init__(
        self,
        adapters: Iterable[ProviderAdapter],
        *,
        api_timeout_seconds: float = 20.0,
        browser_timeout_seconds: float = 40.0,
        fast_tail_seconds: float = 4.0,
        cache_ttl_seconds: float = 900.0,
        cache_max_entries: int = 2048,
        browser_max_concurrency: int = 2,
        attempt_recorder: Callable[[dict[str, Any]], None] | None = None,
        stale_fallback_loader: (
            Callable[[str, QuickSearchCommand], list[SearchResult]] | None
        ) = None,
    ) -> None:
        self._adapters = {adapter.capabilities.source_id: adapter for adapter in adapters}
        self._semaphores = {
            source_id: asyncio.Semaphore(adapter.capabilities.max_concurrency)
            for source_id, adapter in self._adapters.items()
        }
        self._rate_locks = {source_id: asyncio.Lock() for source_id in self._adapters}
        self._browser_semaphore = asyncio.Semaphore(browser_max_concurrency)
        self._states = {source_id: _SourceState() for source_id in self._adapters}
        self.api_timeout_seconds = api_timeout_seconds
        self.browser_timeout_seconds = browser_timeout_seconds
        self.fast_tail_seconds = max(0.0, fast_tail_seconds)
        self.cache_ttl_seconds = cache_ttl_seconds
        self.cache_max_entries = cache_max_entries
        self._attempt_recorder = attempt_recorder
        self._stale_fallback_loader = stale_fallback_loader
        self._cache: dict[tuple, _CacheEntry] = {}
        self._inflight: dict[
            tuple, asyncio.Task[tuple[list[SearchResult], SourceFailure | None]]
        ] = {}
        self._inflight_waiters: dict[tuple, int] = {}
        self._cache_lock = asyncio.Lock()

    def seed_persistent_health(
        self,
        report: dict[str, Any],
        *,
        cooldown_seconds: float = 900.0,
        minimum_failures: int = 3,
    ) -> None:
        """Restore non-browser provider degradation hints across restarts."""
        seed_health_states(
            self._adapters,
            self._states,
            report,
            cooldown_seconds=cooldown_seconds,
            minimum_failures=minimum_failures,
        )

    @property
    def available_sources(self) -> set[str]:
        return set(self._adapters)

    @property
    def configured_sources(self) -> set[str]:
        return {sid for sid, adapter in self._adapters.items() if self._is_configured(adapter)}

    @property
    def source_channels(self) -> dict[str, Channel]:
        """Return the channel actually used by each runtime adapter."""
        return {sid: adapter.capabilities.channel for sid, adapter in self._adapters.items()}

    @property
    def configured_source_channels(self) -> dict[str, Channel]:
        configured = self.configured_sources
        return {sid: ch for sid, ch in self.source_channels.items() if sid in configured}

    async def aclose(self) -> None:
        closers = [
            c() for a in self._adapters.values() if callable(c := getattr(a, "aclose", None))
        ]
        if closers:
            await asyncio.gather(*closers, return_exceptions=True)

    @staticmethod
    def _is_configured(adapter: ProviderAdapter) -> bool:
        explicit = getattr(adapter, "is_configured", None)
        if isinstance(explicit, bool):
            return explicit
        return not adapter.capabilities.requires_credentials or any(
            bool(getattr(adapter, name, None))
            for name in ("api_key", "token", "bearer_token", "client_id")
        )

    async def health(self) -> list[SourceHealth]:
        return await asyncio.gather(
            *(
                inspect_source_health(
                    a, self._states[a.capabilities.source_id], configured=self._is_configured(a)
                )
                for a in self._adapters.values()
            )
        )

    async def search(self, command: QuickSearchCommand) -> QuickSearchResponse:
        sources = normalize_source_ids(command.sources)
        target_hosts = extract_site_hosts(command.query, command.domain)
        if target_hosts:
            eligible = [
                source_id
                for source_id in sources
                if (adapter := self._adapters.get(source_id)) is None
                or adapter.capabilities.supports_domain_filter
                or any(
                    host == native_host or host.endswith(f".{native_host}")
                    for host in target_hosts
                    for native_host in NATIVE_SOURCE_HOSTS.get(source_id, ())
                )
            ]
            if eligible:
                sources = eligible
        is_browser_flags = [
            (adapter := self._adapters.get(source_id)) is not None
            and adapter.capabilities.channel is Channel.BROWSER
            for source_id in sources
        ]
        has_api = any(not flag for flag in is_browser_flags)
        has_browser = any(is_browser_flags)
        if not command.strict_wait and self.fast_tail_seconds > 0 and has_api and has_browser:
            outcomes = await self._search_with_fast_tail(sources, is_browser_flags, command)
        else:
            tasks = [self._search_one(source_id, command) for source_id in sources]
            outcomes = await asyncio.gather(*tasks)
        records: list[SearchResult] = []
        failures: list[SourceFailure] = []
        for source_records, failure in outcomes:
            records.extend(source_records)
            if failure is not None:
                failures.append(failure)
        return QuickSearchResponse(
            query=command.query,
            results=self.merge_records(records),
            failures=failures,
        )

    async def _search_with_fast_tail(
        self,
        sources: list[str],
        is_browser_flags: list[bool],
        command: QuickSearchCommand,
    ) -> list[tuple[list[SearchResult], SourceFailure | None]]:
        outcomes: list[tuple[list[SearchResult], SourceFailure | None] | None] = [None] * len(
            sources
        )
        task_to_idx: dict[asyncio.Task[tuple[list[SearchResult], SourceFailure | None]], int] = {}
        pending: set[asyncio.Task[tuple[list[SearchResult], SourceFailure | None]]] = set()
        for idx, source_id in enumerate(sources):
            task = asyncio.create_task(self._search_one(source_id, command))
            task_to_idx[task] = idx
            pending.add(task)
        pending_browsers = sum(1 for flag in is_browser_flags if flag)
        api_results_count = 0
        api_threshold = min(5, max(1, command.max_results_per_source))
        tail_deadline: float | None = None

        while pending:
            wait_timeout: float | None = None
            if tail_deadline is not None:
                wait_timeout = max(0.0, tail_deadline - monotonic())
            done, pending = await asyncio.wait(
                pending, timeout=wait_timeout, return_when=asyncio.FIRST_COMPLETED
            )
            if not done:
                break
            for task in done:
                idx = task_to_idx[task]
                res = task.result()
                outcomes[idx] = res
                if is_browser_flags[idx]:
                    pending_browsers -= 1
                else:
                    api_results_count += len(res[0])
            if (
                tail_deadline is None
                and api_results_count >= api_threshold
                and pending_browsers > 0
            ):
                tail_deadline = monotonic() + self.fast_tail_seconds

        if pending:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in pending:
                idx = task_to_idx[task]
                sid = sources[idx]
                adapter = self._adapters.get(sid)
                adapter_id = adapter.capabilities.adapter_id if adapter is not None else sid
                outcomes[idx] = (
                    [],
                    SourceFailure(
                        source_id=sid,
                        adapter_id=adapter_id,
                        code="FAST_TAIL_SKIPPED",
                        message=(
                            "skipped slow browser source after fast API results arrived "
                            "within tail budget"
                        ),
                        retryable=True,
                    ),
                )
        return [item if item is not None else ([], None) for item in outcomes]

    async def _search_one(
        self, source_id: str, command: QuickSearchCommand
    ) -> tuple[list[SearchResult], SourceFailure | None]:
        adapter = self._adapters.get(source_id)
        if adapter is None:
            self._record_attempt(
                source_id=source_id,
                adapter_id="unknown",
                channel="unknown",
                outcome="failure",
                command=command,
                code="NOT_AVAILABLE",
                message="source has no configured runtime adapter",
            )
            return [], SourceFailure(
                source_id=source_id,
                adapter_id="unknown",
                code="NOT_AVAILABLE",
                message="source has no configured runtime adapter",
            )
        key = self._cache_key(source_id, command)
        now = monotonic()
        async with self._cache_lock:
            cached = self._cache.get(key)
            if cached is not None and cached.expires_at > now:
                return list(cached.records), cached.failure
            if cached is not None:
                self._cache.pop(key, None)
            task = self._inflight.get(key)
            if task is None:
                task = asyncio.create_task(self._search_uncached(source_id, command, adapter))
                self._inflight[key] = task
            self._inflight_waiters[key] = self._inflight_waiters.get(key, 0) + 1
        cancelled = False
        try:
            outcome = await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            should_cancel_task = False
            async with self._cache_lock:
                remaining = self._inflight_waiters.get(key, 1) - 1
                if remaining <= 0:
                    self._inflight_waiters.pop(key, None)
                    if cancelled and not task.done():
                        should_cancel_task = True
                    if self._inflight.get(key) is task and (task.done() or should_cancel_task):
                        self._inflight.pop(key, None)
                else:
                    self._inflight_waiters[key] = remaining
            if should_cancel_task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        records, failure = outcome
        if (failure is None or records) and self.cache_ttl_seconds > 0:
            async with self._cache_lock:
                self._prune_cache()
                if key not in self._cache and len(self._cache) >= self.cache_max_entries:
                    self._cache.pop(next(iter(self._cache)))
                self._cache[key] = _CacheEntry(
                    expires_at=monotonic() + self.cache_ttl_seconds,
                    records=list(records),
                    failure=failure,
                )
        return list(records), failure

    def _prune_cache(self) -> None:
        now = monotonic()
        expired = [key for key, entry in self._cache.items() if entry.expires_at <= now]
        for key in expired:
            self._cache.pop(key, None)

    async def _search_uncached(
        self,
        source_id: str,
        command: QuickSearchCommand,
        adapter: ProviderAdapter,
    ) -> tuple[list[SearchResult], SourceFailure | None]:
        if adapter.capabilities.channel is Channel.BROWSER:
            async with self._browser_semaphore:
                return await self._search_uncached_bounded(source_id, command, adapter)
        return await self._search_uncached_bounded(source_id, command, adapter)

    def _circuit_skip_outcome(
        self, source_id: str, adapter: ProviderAdapter, command: QuickSearchCommand
    ) -> tuple[list[SearchResult], SourceFailure]:
        message = "source is temporarily paused after repeated provider failures"
        self._record_attempt(
            source_id=source_id,
            adapter_id=adapter.capabilities.adapter_id,
            channel=adapter.capabilities.channel.value,
            outcome="circuit_skip",
            command=command,
            code="CIRCUIT_OPEN",
            message=message,
            retryable=True,
        )
        return [], SourceFailure(
            source_id=source_id,
            adapter_id=adapter.capabilities.adapter_id,
            code="CIRCUIT_OPEN",
            message=message,
            retryable=True,
        )

    async def _search_uncached_bounded(
        self,
        source_id: str,
        command: QuickSearchCommand,
        adapter: ProviderAdapter,
    ) -> tuple[list[SearchResult], SourceFailure | None]:
        state = self._states[source_id]
        if state.open_until > monotonic():
            return self._circuit_skip_outcome(source_id, adapter, command)
        query_text = (
            command.query
            if adapter.capabilities.supports_domain_filter
            else rewrite_query_for_native_source(command.query, source_id)
        )
        request = SearchRequest(
            query_id=uuid4(),
            query=query_text,
            language=command.language,
            max_results=command.max_results_per_source,
            domain=command.domain,
        )
        async with self._semaphores[source_id]:
            if state.open_until > monotonic():
                return self._circuit_skip_outcome(source_id, adapter, command)
            minimum_interval = float(getattr(adapter, "min_interval_seconds", 0.0))
            started_at = monotonic()
            timeout = (
                self.browser_timeout_seconds
                if adapter.capabilities.channel is Channel.BROWSER
                else self.api_timeout_seconds
            )
            try:
                async with self._rate_locks[source_id]:
                    delay = state.next_allowed_at - monotonic()
                    if delay > 0:
                        await asyncio.sleep(delay)
                    state.next_allowed_at = monotonic() + minimum_interval
                with tracer.start_as_current_span(
                    "provider.search",
                    attributes={
                        "source.id": source_id,
                        "adapter.id": adapter.capabilities.adapter_id,
                    },
                ):
                    search_requests.add(1, {"source.id": source_id})
                    async with asyncio.timeout(timeout):
                        records = [item async for item in adapter.search(request)]
                fallback_failure = self._fallback_failure(records, adapter)
                if fallback_failure is not None:
                    state.consecutive_failures = 1
                    state.open_until = 0.0
                    state.last_failure_code = fallback_failure.code
                    state.last_error = fallback_failure.message
                    state.last_failure_at = datetime.now(UTC)
                    self._record_attempt(
                        source_id=source_id,
                        adapter_id=adapter.capabilities.adapter_id,
                        channel=adapter.capabilities.channel.value,
                        outcome="recovered",
                        command=command,
                        code=fallback_failure.code,
                        message=fallback_failure.message,
                        retryable=True,
                        latency_ms=int((monotonic() - started_at) * 1000),
                        result_count=len(records),
                    )
                    return records, fallback_failure
                state.consecutive_failures = 0
                state.open_until = 0.0
                state.last_failure_code = None
                state.last_error = None
                state.last_success_at = datetime.now(UTC)
                self._record_attempt(
                    source_id=source_id,
                    adapter_id=adapter.capabilities.adapter_id,
                    channel=adapter.capabilities.channel.value,
                    outcome="success",
                    command=command,
                    latency_ms=int((monotonic() - started_at) * 1000),
                    result_count=len(records),
                )
                return records, None
            except TimeoutError:
                msg = f"source exceeded its {timeout:g}s latency budget"
                return self._handle_failed_attempt(
                    source_id, adapter, command, "TIMEOUT", msg, True, started_at
                )
            except ProviderError as error:
                return self._handle_failed_attempt(
                    source_id, adapter, command, error.code, str(error), error.retryable, started_at
                )
            except Exception as error:  # isolate an adapter bug from other sources
                return self._handle_failed_attempt(
                    source_id, adapter, command, "ADAPTER_ERROR", str(error),
                    False, started_at, recover_stale=False,
                )
            finally:
                if minimum_interval > 0:
                    async with self._rate_locks[source_id]:
                        state.next_allowed_at = max(
                            state.next_allowed_at, monotonic() + minimum_interval
                        )

    def _handle_failed_attempt(
        self,
        source_id: str,
        adapter: ProviderAdapter,
        command: QuickSearchCommand,
        code: str,
        message: str,
        retryable: bool,
        started_at: float,
        *,
        recover_stale: bool = True,
    ) -> tuple[list[SearchResult], SourceFailure]:
        self._record_failure(source_id, code, retryable, message)
        self._record_attempt(
            source_id=source_id, adapter_id=adapter.capabilities.adapter_id,
            channel=adapter.capabilities.channel.value, outcome="failure", command=command,
            code=code, message=message, retryable=retryable,
            latency_ms=int((monotonic() - started_at) * 1000),
        )
        search_failures.add(1, {"source.id": source_id, "error.code": code})
        failure = SourceFailure(
            source_id=source_id, adapter_id=adapter.capabilities.adapter_id,
            code=code, message=message, retryable=retryable,
        )
        if not recover_stale:
            return [], failure
        return self._recover_from_stale_cache(source_id, command, adapter, failure)

    def _recover_from_stale_cache(
        self,
        source_id: str,
        command: QuickSearchCommand,
        adapter: ProviderAdapter,
        failure: SourceFailure,
    ) -> tuple[list[SearchResult], SourceFailure]:
        return recover_from_stale_cache(
            self._stale_fallback_loader, self._attempt_recorder,
            source_id=source_id, command=command, adapter=adapter, failure=failure,
        )

    @staticmethod
    def _cache_key(source_id: str, command: QuickSearchCommand) -> tuple:
        return (
            source_id,
            " ".join(command.query.casefold().split()),
            (command.language or "").casefold(),
            command.max_results_per_source,
            (command.domain or "").casefold(),
        )

    def _record_failure(
        self, source_id: str, code: str, retryable: bool, message: str | None = None
    ) -> None:
        adapter = self._adapters[source_id]
        record_source_failure(
            self._states[source_id],
            adapter,
            is_browser=adapter.capabilities.channel is Channel.BROWSER,
            code=code,
            retryable=retryable,
            message=message,
        )

    @staticmethod
    def _fallback_failure(
        records: list[SearchResult], adapter: ProviderAdapter
    ) -> SourceFailure | None:
        return build_fallback_failure(records, adapter)

    def _record_attempt(self, **kwargs: Any) -> None:
        record_search_attempt(self._attempt_recorder, **kwargs)

    @classmethod
    def merge_records(cls, records: list[SearchResult]) -> list[MergedSearchResult]:
        """Merge provider or Agent-supplied discoveries without losing provenance."""
        return merge_records(records)

    _merge = merge_records
    _canonical_key = staticmethod(canonical_key)
