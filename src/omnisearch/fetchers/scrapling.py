import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Any

from omnisearch.fetchers.base import ContentFetcher, FetchPolicyError
from omnisearch.fetchers.google_ready import fetch_until_ready
from omnisearch.fetchers.models import FetchedDocument, FetchMode, FetchRequest
from omnisearch.fetchers.scrapling_options import (
    UNSAFE_CHROMIUM_FLAGS as _UNSAFE_CHROMIUM_FLAGS,
)
from omnisearch.fetchers.scrapling_options import (
    build_browser_options,
    build_session_fetch_kwargs,
    build_session_key,
    http_proxy_options,
    response_to_document,
    sanitize_browser_args,
    validate_profile,
)

__all__ = [
    "ScraplingFetcher",
    "ScraplingUnavailable",
    "_UNSAFE_CHROMIUM_FLAGS",
]


class ScraplingUnavailable(RuntimeError):
    pass


@dataclass
class _PooledStealthySession:
    session: Any
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_used_at: float = field(default_factory=monotonic)
    uses: int = 0


class ScraplingFetcher(ContentFetcher):
    """Scrapling adapter with explicit browser isolation and secret resolution."""

    backend_name = "scrapling_chrome"

    def __init__(
        self,
        *,
        http_fetch: Callable[..., Awaitable[Any]] | None = None,
        chrome_fetch: Callable[..., Awaitable[Any]] | None = None,
        chrome_session_factory: Callable[..., Any] | None = None,
        cdp_session_factory: Callable[..., Any] | None = None,
        secret_resolver: Callable[[str], Any] | None = None,
        disable_gpu: bool = True,
        disable_background_downloads: bool = False,
        enable_session_pool: bool = True,
        pool_idle_seconds: float = 300.0,
        pool_max_sessions: int = 4,
        pool_max_uses: int = 25,
    ) -> None:
        self._http_fetch = http_fetch
        self._chrome_fetch = chrome_fetch
        self._chrome_session_factory = chrome_session_factory
        self._cdp_session_factory = cdp_session_factory
        self._secret_resolver = secret_resolver
        self.disable_gpu = disable_gpu
        self.disable_background_downloads = disable_background_downloads
        self.enable_session_pool = enable_session_pool
        self.pool_idle_seconds = pool_idle_seconds
        self.pool_max_sessions = pool_max_sessions
        self.pool_max_uses = pool_max_uses
        self._sessions: dict[tuple[Any, ...], _PooledStealthySession] = {}
        self._sessions_lock: asyncio.Lock | None = None
        self._sessions_loop: asyncio.AbstractEventLoop | None = None
        self._reaper_task: asyncio.Task[None] | None = None

    def _ensure_session_pool_state(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._sessions_loop is not loop or self._sessions_lock is None:
            self._sessions = {}
            self._sessions_lock = asyncio.Lock()
            self._sessions_loop = loop
            self._reaper_task = None
        return self._sessions_lock

    def pool_stats(self) -> dict[str, Any]:
        entries = list(self._sessions.values())
        return {
            "enabled": self.enable_session_pool,
            "active_sessions": len(entries),
            "busy_sessions": sum(1 for entry in entries if entry.lock.locked()),
            "max_sessions": self.pool_max_sessions,
            "idle_seconds": self.pool_idle_seconds,
            "max_uses": self.pool_max_uses,
        }

    def active_profile_dirs(self) -> set[Path]:
        return {Path(key[0]) for key in self._sessions if key and key[0]}

    @staticmethod
    def _sanitize_browser_args(
        args: Sequence[str],
        *,
        disable_gpu: bool,
        disable_background_downloads: bool = False,
    ) -> list[str]:
        return sanitize_browser_args(
            args,
            disable_gpu=disable_gpu,
            disable_background_downloads=disable_background_downloads,
        )

    def _sanitize_session(self, session: Any, request: FetchRequest) -> None:
        browser_options = getattr(session, "_browser_options", None)
        if not isinstance(browser_options, dict):
            return
        args = browser_options.get("args")
        if args is None and self.disable_background_downloads:
            args = []
        if isinstance(args, (list, tuple)):
            browser_options["args"] = self._sanitize_browser_args(
                args,
                disable_gpu=self.disable_gpu and request.headless,
                disable_background_downloads=self.disable_background_downloads,
            )

    def _create_session(
        self,
        request: FetchRequest,
        proxy: Any,
        *,
        max_pages: int | None = None,
    ) -> Any:
        factory = self._get_chrome_session_factory()
        extra = {"max_pages": max_pages} if max_pages is not None else {}
        session = factory(
            **build_browser_options(request, proxy, session_defaults=True),
            real_chrome=True,
            user_data_dir=request.chrome_user_data_dir,
            **extra,
        )
        self._sanitize_session(session, request)
        return session

    @staticmethod
    def _session_fetch_kwargs(request: FetchRequest) -> dict[str, Any]:
        return build_session_fetch_kwargs(request)

    @staticmethod
    def _session_key(request: FetchRequest, proxy: Any) -> tuple[Any, ...]:
        return build_session_key(request, proxy)

    @staticmethod
    async def _close_session(entry: _PooledStealthySession) -> None:
        with suppress(Exception):
            await entry.session.close()

    async def _evict_stale_sessions_locked(
        self,
        *,
        max_entries: int | None = None,
    ) -> list[_PooledStealthySession]:
        now = monotonic()
        stale_keys = [
            key
            for key, entry in self._sessions.items()
            if not entry.lock.locked()
            and (
                now - entry.last_used_at >= self.pool_idle_seconds
                or entry.uses >= self.pool_max_uses
            )
        ]
        evicted = [self._sessions.pop(key) for key in stale_keys]
        if max_entries is not None:
            while len(self._sessions) > max_entries:
                idle = [
                    (entry.last_used_at, key)
                    for key, entry in self._sessions.items()
                    if not entry.lock.locked()
                ]
                if not idle:
                    break
                idle.sort()
                evicted.append(self._sessions.pop(idle[0][1]))
        return evicted

    def _ensure_reaper_locked(self) -> None:
        if self.pool_idle_seconds <= 0 or not self._sessions:
            return
        if self._reaper_task is None or self._reaper_task.done():
            self._reaper_task = asyncio.create_task(self._reap_idle_loop())

    async def _reap_idle_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            lock = self._sessions_lock
            if lock is None or self._sessions_loop is not loop:
                return
            evicted: list[_PooledStealthySession] = []
            delay: float | None = None
            async with lock:
                if self._sessions_loop is not loop:
                    return
                evicted = await self._evict_stale_sessions_locked(
                    max_entries=self.pool_max_sessions
                )
                if not self._sessions:
                    if self._reaper_task is asyncio.current_task():
                        self._reaper_task = None
                else:
                    now = monotonic()
                    unlocked_deadlines = [
                        entry.last_used_at + self.pool_idle_seconds
                        for entry in self._sessions.values()
                        if not entry.lock.locked()
                    ]
                    if unlocked_deadlines:
                        delay = max(0.05, min(unlocked_deadlines) - now)
                    else:
                        delay = max(0.05, self.pool_idle_seconds)
            for stale in evicted:
                await self._close_session(stale)
            if delay is None:
                return
            await asyncio.sleep(delay)

    async def aclose(self) -> None:
        if self._sessions_lock is None:
            self._sessions.clear()
            self._reaper_task = None
            return
        loop = asyncio.get_running_loop()
        if self._sessions_loop is not loop:
            self._sessions.clear()
            self._reaper_task = None
            return
        lock = self._ensure_session_pool_state()
        async with lock:
            entries = list(self._sessions.values())
            self._sessions.clear()
            reaper = self._reaper_task
            self._reaper_task = None
        if reaper is not None and not reaper.done() and reaper is not asyncio.current_task():
            reaper.cancel()
            with suppress(asyncio.CancelledError):
                await reaper
        for entry in entries:
            await self._close_session(entry)

    async def _fetch_unpooled_chrome(self, request: FetchRequest, proxy: Any) -> Any:
        session = self._create_session(request, proxy)
        try:
            await session.start()
            return await fetch_until_ready(
                session, request, self._session_fetch_kwargs(request)
            )
        finally:
            with suppress(Exception):
                await session.close()

    async def _fetch_pooled_chrome(self, request: FetchRequest, proxy: Any) -> Any:
        pool_lock = self._ensure_session_pool_state()
        key = self._session_key(request, proxy)
        async with pool_lock:
            evicted = await self._evict_stale_sessions_locked(
                max_entries=self.pool_max_sessions
            )
            entry = self._sessions.get(key)
        for stale in evicted:
            await self._close_session(stale)

        if entry is None:
            session = self._create_session(request, proxy, max_pages=2)
            try:
                await session.start()
            except BaseException:
                with suppress(Exception):
                    await session.close()
                raise
            launched = _PooledStealthySession(session=session)
            overflow: list[_PooledStealthySession] = []
            async with pool_lock:
                existing = self._sessions.get(key)
                if existing is None:
                    overflow = await self._evict_stale_sessions_locked(
                        max_entries=max(0, self.pool_max_sessions - 1)
                    )
                    self._sessions[key] = launched
                    entry = launched
                    extra = None
                else:
                    entry = existing
                    extra = launched
                self._ensure_reaper_locked()
            if extra is not None:
                await self._close_session(extra)
            for stale in overflow:
                await self._close_session(stale)

        tainted = False
        async with entry.lock:
            try:
                return await fetch_until_ready(
                    entry.session, request, self._session_fetch_kwargs(request)
                )
            except BaseException as error:
                is_timeout = (
                    isinstance(error, TimeoutError)
                    or type(error).__name__ == "TimeoutError"
                )
                tainted = not is_timeout or not bool(
                    getattr(entry.session, "_is_alive", True)
                )
                raise
            finally:
                entry.uses += 1
                entry.last_used_at = monotonic()
                if tainted or entry.uses >= self.pool_max_uses:
                    async with pool_lock:
                        if self._sessions.get(key) is entry:
                            self._sessions.pop(key, None)
                    await self._close_session(entry)
                else:
                    close_pages = getattr(entry.session, "close_pages", None)
                    if callable(close_pages):
                        with suppress(Exception):
                            await close_pages()
                    async with pool_lock:
                        if self._sessions.get(key) is entry:
                            self._ensure_reaper_locked()

    async def fetch(self, request: FetchRequest) -> FetchedDocument:
        self._validate_profile(request)
        proxy = await asyncio.to_thread(
            self._resolve_proxy, request.proxy_secret_ref
        )
        if request.mode is FetchMode.HTTP:
            response = await self._get_http_fetch()(
                str(request.url),
                timeout=request.timeout_ms,
                **self._http_proxy_options(proxy),
                impersonate="chrome",
                retries=request.retries,
                retry_delay=max(0, request.retry_delay_ms // 1000),
                follow_redirects="safe",
            )
        elif request.mode is FetchMode.CHROME_MANAGED:
            if self._chrome_fetch is not None:
                response = await self._get_chrome_fetch()(
                    str(request.url),
                    **self._browser_options(request, proxy),
                    real_chrome=True,
                    user_data_dir=request.chrome_user_data_dir,
                )
            elif self.enable_session_pool:
                response = await self._fetch_pooled_chrome(request, proxy)
            else:
                response = await self._fetch_unpooled_chrome(request, proxy)
        elif request.mode is FetchMode.CHROME_CDP:
            factory = self._get_cdp_session_factory()
            async with factory(
                request.cdp_url,
                new_context=request.cdp_new_context,
                locale=request.locale,
                proxy=proxy,
            ) as session:
                response = await session.fetch(
                    str(request.url),
                    timeout=request.timeout_ms,
                    network_idle=request.network_idle,
                    pierce_shadow=request.pierce_shadow,
                )
        else:
            raise FetchPolicyError("ego-browser requests must use the dedicated ego adapter")
        return self._to_document(request, response)

    @staticmethod
    def _http_proxy_options(proxy: Any) -> dict[str, Any]:
        return http_proxy_options(proxy)

    @staticmethod
    def _browser_options(request: FetchRequest, proxy: Any) -> dict[str, Any]:
        return build_browser_options(request, proxy)

    @staticmethod
    def _validate_profile(request: FetchRequest) -> None:
        validate_profile(request)

    def _resolve_proxy(self, secret_ref: str | None) -> Any:
        if secret_ref is None:
            return None
        if self._secret_resolver is None:
            raise FetchPolicyError("a proxy secret reference requires a Secret Store resolver")
        return self._secret_resolver(secret_ref)

    @staticmethod
    def _to_document(request: FetchRequest, response: Any) -> FetchedDocument:
        return response_to_document(request, response)

    def _get_http_fetch(self) -> Callable[..., Awaitable[Any]]:
        if self._http_fetch is None:
            try:
                from scrapling.fetchers import AsyncFetcher
            except ImportError as error:
                raise ScraplingUnavailable(
                    "install OmniSearch with: pip install -e .[browser]"
                ) from error
            self._http_fetch = AsyncFetcher.get
        return self._http_fetch

    def _get_chrome_fetch(self) -> Callable[..., Awaitable[Any]]:
        if self._chrome_fetch is None:
            try:
                from scrapling.fetchers import StealthyFetcher
            except ImportError as error:
                raise ScraplingUnavailable(
                    "install OmniSearch with: pip install -e .[browser]"
                ) from error
            self._chrome_fetch = StealthyFetcher.async_fetch
        return self._chrome_fetch

    def _get_chrome_session_factory(self) -> Callable[..., Any]:
        if self._chrome_session_factory is None:
            try:
                from scrapling.fetchers import AsyncStealthySession
            except ImportError as error:
                raise ScraplingUnavailable(
                    "install OmniSearch with: pip install -e .[browser]"
                ) from error
            self._chrome_session_factory = AsyncStealthySession
        return self._chrome_session_factory

    def _get_cdp_session_factory(self) -> Callable[..., Any]:
        if self._cdp_session_factory is None:
            try:
                from scrapling.engines._browsers._remote import AsyncRemoteSession
            except ImportError as error:
                raise ScraplingUnavailable(
                    "install OmniSearch with: pip install -e .[browser]"
                ) from error
            self._cdp_session_factory = AsyncRemoteSession
        return self._cdp_session_factory
