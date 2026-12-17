import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import urlparse

from omnisearch.fetchers.base import ContentFetcher, FetchPolicyError
from omnisearch.fetchers.camoufox import (
    CamoufoxFetcher,
    StealthBrowserUnavailable,
    _subprocess_options,
    validate_managed_browser_request,
)
from omnisearch.fetchers.models import FetchedDocument, FetchRequest
from omnisearch.fetchers.scrapling_options import BLOAT_PREVENTION_CHROMIUM_FLAGS

__all__ = [
    "CamoufoxFetcher",
    "PatchrightFetcher",
    "StealthBrowserUnavailable",
    "_subprocess_options",
]


@dataclass
class _PooledPatchrightEntry:
    manager: Any
    context: Any
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_used_at: float = field(default_factory=monotonic)
    uses: int = 0


class PatchrightFetcher(ContentFetcher):
    """Use the installed Chrome through Patchright without sharing the daily profile."""

    backend_name = "patchright_chrome"

    def __init__(
        self,
        *,
        channel: str = "chrome",
        headless: bool = True,
        disable_gpu: bool = True,
        disable_background_downloads: bool = False,
        secret_resolver: Callable[[str], Any] | None = None,
        enable_pool: bool = True,
        pool_idle_seconds: float = 300.0,
        pool_max_contexts: int = 4,
        pool_max_uses: int = 25,
    ) -> None:
        self.channel = channel
        self.headless = headless
        self.disable_gpu = disable_gpu
        self.disable_background_downloads = disable_background_downloads
        self._secret_resolver = secret_resolver
        self.enable_pool = enable_pool
        self.pool_idle_seconds = pool_idle_seconds
        self.pool_max_contexts = pool_max_contexts
        self.pool_max_uses = pool_max_uses
        self._pool: dict[tuple[str, str, str, bool], _PooledPatchrightEntry] = {}
        self._pool_lock: asyncio.Lock | None = None
        self._pool_loop: asyncio.AbstractEventLoop | None = None
        self._reaper_task: asyncio.Task[None] | None = None

    def pool_stats(self) -> dict[str, Any]:
        entries = list(self._pool.values())
        return {
            "enabled": self.enable_pool,
            "active_contexts": len(entries),
            "busy_contexts": sum(1 for entry in entries if entry.lock.locked()),
            "max_contexts": self.pool_max_contexts,
            "idle_seconds": self.pool_idle_seconds,
            "max_uses": self.pool_max_uses,
        }

    def active_profile_dirs(self) -> set[Path]:
        return {Path(key[0]) for key in self._pool if key and key[0]}

    def _ensure_pool_state(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._pool_loop is not loop or self._pool_lock is None:
            self._pool = {}
            self._pool_lock = asyncio.Lock()
            self._pool_loop = loop
            self._reaper_task = None
        return self._pool_lock

    @staticmethod
    def _pool_key(
        request: FetchRequest, profile: Path, proxy: Any
    ) -> tuple[str, str, str, bool]:
        proxy_key = json.dumps(proxy, sort_keys=True) if proxy is not None else ""
        return (
            str(profile.expanduser().resolve()),
            proxy_key,
            request.locale or "",
            bool(request.bypass_system_proxy and proxy is None),
        )

    @staticmethod
    async def _close_entry(entry: _PooledPatchrightEntry) -> None:
        with suppress(Exception):
            await entry.context.close()
        with suppress(Exception):
            await entry.manager.__aexit__(None, None, None)

    async def _evict_stale_locked(
        self,
        *,
        max_entries: int | None = None,
    ) -> list[_PooledPatchrightEntry]:
        now = monotonic()
        stale_keys = [
            key
            for key, entry in self._pool.items()
            if not entry.lock.locked()
            and (
                now - entry.last_used_at >= self.pool_idle_seconds
                or entry.uses >= self.pool_max_uses
            )
        ]
        evicted = [self._pool.pop(key) for key in stale_keys]
        if max_entries is not None:
            while len(self._pool) > max_entries:
                idle_candidates = [
                    (entry.last_used_at, key)
                    for key, entry in self._pool.items()
                    if not entry.lock.locked()
                ]
                if not idle_candidates:
                    break
                idle_candidates.sort()
                evicted.append(self._pool.pop(idle_candidates[0][1]))
        return evicted

    def _ensure_reaper_locked(self) -> None:
        if self.pool_idle_seconds <= 0 or not self._pool:
            return
        if self._reaper_task is None or self._reaper_task.done():
            self._reaper_task = asyncio.create_task(self._reap_idle_loop())

    async def _reap_idle_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            lock = self._pool_lock
            if lock is None or self._pool_loop is not loop:
                return
            evicted: list[_PooledPatchrightEntry] = []
            delay: float | None = None
            async with lock:
                if self._pool_loop is not loop:
                    return
                evicted = await self._evict_stale_locked(max_entries=self.pool_max_contexts)
                if not self._pool:
                    if self._reaper_task is asyncio.current_task():
                        self._reaper_task = None
                else:
                    now = monotonic()
                    unlocked_deadlines = [
                        entry.last_used_at + self.pool_idle_seconds
                        for entry in self._pool.values()
                        if not entry.lock.locked()
                    ]
                    if unlocked_deadlines:
                        delay = max(0.05, min(unlocked_deadlines) - now)
                    else:
                        delay = max(0.05, self.pool_idle_seconds)
            for stale in evicted:
                await self._close_entry(stale)
            if delay is None:
                return
            await asyncio.sleep(delay)

    async def aclose(self) -> None:
        if self._pool_lock is None:
            self._pool.clear()
            self._reaper_task = None
            return
        loop = asyncio.get_running_loop()
        if self._pool_loop is not loop:
            self._pool.clear()
            self._reaper_task = None
            return
        pool_lock = self._ensure_pool_state()
        async with pool_lock:
            entries = list(self._pool.values())
            self._pool.clear()
            reaper = self._reaper_task
            self._reaper_task = None
        if reaper is not None and not reaper.done() and reaper is not asyncio.current_task():
            reaper.cancel()
            with suppress(asyncio.CancelledError):
                await reaper
        for entry in entries:
            await self._close_entry(entry)

    async def fetch(self, request: FetchRequest) -> FetchedDocument:
        self._validate(request)
        started_at = asyncio.get_running_loop().time()
        proxy = await asyncio.to_thread(
            self._resolve_proxy, request.proxy_secret_ref
        )
        profile = Path(request.chrome_user_data_dir or "") / "patchright"
        profile.mkdir(parents=True, exist_ok=True)
        async with self._context(request, profile, proxy) as context:
            new_page = getattr(context, "new_page", None)
            created_page = callable(new_page)
            if created_page:
                page = await new_page()
            else:
                page = context.pages[0]
            try:
                if request.block_ads or request.disable_resources or request.blocked_domains:
                    await page.route("**/*", self._route_handler(request))
                response = await page.goto(
                    str(request.url),
                    wait_until="domcontentloaded",
                    timeout=request.timeout_ms,
                )
                elapsed_ms = int((asyncio.get_running_loop().time() - started_at) * 1000)
                await self._settle(page, request, max(250, request.timeout_ms - elapsed_ms))
                raw_html = await page.content()
                markdown = await self._body_text(page)
                final_url = page.url
                status = response.status if response else 200
                headers = await response.all_headers() if response else {}
            finally:
                if created_page:
                    with suppress(Exception):
                        await page.close()
        return FetchedDocument(
            url=request.url,
            final_url=final_url,
            mode=request.mode,
            status_code=status,
            content_type=headers.get("content-type"),
            markdown=markdown,
            raw_html=raw_html,
            metadata={
                "engine": self.backend_name,
                "channel": self.channel,
                "headless": self.headless,
                "proxy_used": request.proxy_secret_ref is not None,
                "system_proxy_bypassed": request.bypass_system_proxy and proxy is None,
            },
        )

    def _launch_options(
        self, request: FetchRequest, profile: Path, proxy: Any
    ) -> dict[str, Any]:
        options: dict[str, Any] = {
            "user_data_dir": str(profile),
            "channel": self.channel,
            "headless": self.headless,
        }
        args: list[str] = []
        if self.disable_gpu and self.headless:
            args.append("--disable-gpu")
        if request.bypass_system_proxy:
            if proxy:
                # Explicit proxy overrides Windows system proxy directly; passing
                # --no-proxy-server/--proxy-bypass-list=* alongside proxy forces
                # direct connections in Chromium and breaks proxied sites.
                args.append("--disable-quic")
            else:
                # Chromium otherwise inherits the Windows proxy configuration. A
                # latency-selected proxy group may change exit nodes between
                # requests, which Google treats as a suspicious session change.
                args.extend(
                    [
                        "--no-proxy-server",
                        "--proxy-bypass-list=*",
                        "--disable-quic",
                    ]
                )
        if self.disable_background_downloads:
            for flag in BLOAT_PREVENTION_CHROMIUM_FLAGS:
                if flag not in args:
                    args.append(flag)
        if args:
            options["args"] = args
        if request.locale:
            options["locale"] = request.locale
        if proxy:
            options["proxy"] = proxy
        return options

    async def _launch_entry(
        self, request: FetchRequest, profile: Path, proxy: Any
    ) -> _PooledPatchrightEntry:
        try:
            from patchright.async_api import async_playwright
        except ImportError as error:
            raise StealthBrowserUnavailable(
                "Patchright is not installed; install OmniSearch with the browser extra"
            ) from error
        manager = async_playwright()
        playwright = await manager.__aenter__()
        options = self._launch_options(request, profile, proxy)
        try:
            context = await playwright.chromium.launch_persistent_context(**options)
        except BaseException:
            with suppress(Exception):
                await manager.__aexit__(None, None, None)
            raise
        return _PooledPatchrightEntry(manager=manager, context=context)

    @asynccontextmanager
    async def _context(
        self, request: FetchRequest, profile: Path, proxy: Any
    ) -> AsyncIterator[Any]:
        if not self.enable_pool:
            entry = await self._launch_entry(request, profile, proxy)
            try:
                yield entry.context
            finally:
                await self._close_entry(entry)
            return

        pool_lock = self._ensure_pool_state()
        key = self._pool_key(request, profile, proxy)
        evicted: list[_PooledPatchrightEntry] = []
        async with pool_lock:
            evicted = await self._evict_stale_locked(max_entries=self.pool_max_contexts)
            entry = self._pool.get(key)
        for stale in evicted:
            await self._close_entry(stale)

        if entry is None:
            launched = await self._launch_entry(request, profile, proxy)
            overflow: list[_PooledPatchrightEntry] = []
            async with pool_lock:
                existing = self._pool.get(key)
                if existing is None:
                    overflow = await self._evict_stale_locked(
                        max_entries=max(0, self.pool_max_contexts - 1)
                    )
                    self._pool[key] = launched
                    entry = launched
                    extra = None
                else:
                    entry = existing
                    extra = launched
                self._ensure_reaper_locked()
            if extra is not None:
                await self._close_entry(extra)
            for stale in overflow:
                await self._close_entry(stale)

        tainted = False
        async with entry.lock:
            try:
                yield entry.context
            except BaseException:
                tainted = True
                raise
            finally:
                entry.uses += 1
                entry.last_used_at = monotonic()
                if tainted or entry.uses >= self.pool_max_uses:
                    async with pool_lock:
                        if self._pool.get(key) is entry:
                            self._pool.pop(key, None)
                    await self._close_entry(entry)
                else:
                    async with pool_lock:
                        if self._pool.get(key) is entry:
                            self._ensure_reaper_locked()

    @staticmethod
    async def _settle(page: Any, request: FetchRequest, remaining_ms: int) -> None:
        if request.wait_selector:
            with suppress(Exception):
                await page.wait_for_selector(
                    request.wait_selector, timeout=min(5_000, remaining_ms)
                )
        if request.network_idle:
            with suppress(Exception):
                await page.wait_for_load_state(
                    "networkidle", timeout=min(request.timeout_ms, 10_000)
                )
        if request.wait_after_load_ms:
            await page.wait_for_timeout(request.wait_after_load_ms)

    @staticmethod
    async def _body_text(page: Any) -> str:
        try:
            return await page.locator("body").inner_text(timeout=5_000)
        except Exception:
            return ""

    @staticmethod
    def _route_handler(request: FetchRequest):
        blocked_domains = tuple(
            domain.strip().lower().lstrip(".")
            for domain in request.blocked_domains
            if domain and domain.strip()
        )

        async def handle(route: Any) -> None:
            resource_type = route.request.resource_type
            raw_url = route.request.url
            url = raw_url.casefold()
            blocked_type = request.disable_resources and resource_type in {"image", "media", "font"}
            blocked_ad = request.block_ads and any(
                marker in url
                for marker in ("doubleclick.net", "googlesyndication.com", "/ads/", "adservice.")
            )
            hostname = (urlparse(raw_url).hostname or "").lower().rstrip(".")
            blocked_domain = bool(
                hostname
                and blocked_domains
                and any(
                    hostname == domain or hostname.endswith(f".{domain}")
                    for domain in blocked_domains
                )
            )
            await (
                route.abort()
                if blocked_type or blocked_ad or blocked_domain
                else route.continue_()
            )

        return handle

    @staticmethod
    def _validate(request: FetchRequest) -> None:
        validate_managed_browser_request(request)

    def _resolve_proxy(self, secret_ref: str | None) -> Any:
        if secret_ref is None:
            return None
        if self._secret_resolver is None:
            raise FetchPolicyError("a proxy secret reference requires a Secret Store resolver")
        return self._secret_resolver(secret_ref)
