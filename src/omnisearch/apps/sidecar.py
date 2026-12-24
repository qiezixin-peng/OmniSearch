from __future__ import annotations

import argparse
import asyncio
import base64
import contextvars
import hashlib
import hmac
import inspect
import ipaddress
import math
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Any, Literal
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import Field, HttpUrl, ValidationError, field_validator, model_validator

from omnisearch import __version__
from omnisearch.config import Settings, get_settings
from omnisearch.domain.models import StrictModel
from omnisearch.fetchers.base import FetchPolicyError
from omnisearch.fetchers.camoufox import CamoufoxFetcher, StealthBrowserUnavailable
from omnisearch.fetchers.models import FetchedDocument, FetchMode, FetchRequest
from omnisearch.fetchers.scrapling import ScraplingFetcher, ScraplingUnavailable
from omnisearch.fetchers.scrapling_options import validate_profile
from omnisearch.fetchers.stealth import PatchrightFetcher
from omnisearch.security import UnsafeUrlError, validate_public_url
from omnisearch.services.interact import PageAction
from omnisearch.services.interact_backends import (
    _WINDOWS_RESERVED_NAMES,
    InteractSession,
    UrlValidator,
    cleanup_failed_new_session,
    cleanup_unsafe_session,
    close_interact_entry,
    evict_oldest_session,
    finalize_session_state,
    resolve_interact_profile_dir,
    run_patchright_session,
)

DEFAULT_SIDECAR_HOST = "127.0.0.1"
DEFAULT_SIDECAR_PORT = 18020
DEFAULT_IDLE_SHUTDOWN_SECONDS = 300.0
SIDECAR_TOKEN_HEADER = "X-OmniSearch-Sidecar-Token"
SIDECAR_PROXY_SECRET_REF = "omnisearch://sidecar-proxy"

_ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks5"})
_ACTIVE_PROXY: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "omnisearch_sidecar_active_proxy",
    default=None,
)
_SENTINEL = object()

SidecarBackendName = Literal["patchright_chrome", "scrapling_chrome", "camoufox"]
SidecarFetchMode = Literal["http", "chrome_managed", "chrome_cdp"]


def is_loopback_host(host: str) -> bool:
    """Return True only for localhost or explicit IP loopback addresses."""
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if not cleaned:
        return False
    if cleaned.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def parse_sidecar_proxy_url(proxy_url: str) -> dict[str, str]:
    """Validate and convert an explicit proxy URL into a Playwright proxy dict."""
    raw = proxy_url.strip()
    if not raw:
        raise ValueError("proxy_url must not be empty")
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in _ALLOWED_PROXY_SCHEMES:
        raise ValueError("proxy_url scheme must be one of http, https, or socks5")
    if not parts.hostname:
        raise ValueError("proxy_url must include a hostname")
    if parts.query or parts.fragment or parts.path not in {"", "/"}:
        raise ValueError("proxy_url must not include a path, query, or fragment")
    try:
        port = parts.port
    except ValueError as error:
        raise ValueError("proxy_url has an invalid port") from error
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("proxy_url port must be between 1 and 65535")

    host_fmt = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    port_suffix = f":{port}" if port is not None else ""
    proxy: dict[str, str] = {"server": f"{scheme}://{host_fmt}{port_suffix}"}
    if parts.username is not None or parts.password is not None:
        proxy["username"] = unquote(parts.username or "")
        proxy["password"] = unquote(parts.password or "")
    return proxy


class SidecarProxyResolver:
    """In-memory per-request proxy resolver backed by ContextVar isolation."""

    def __init__(self, proxy_ref: str = SIDECAR_PROXY_SECRET_REF) -> None:
        self.proxy_ref = proxy_ref

    @contextmanager
    def bind(self, proxy_url: str | None) -> Iterator[str | None]:
        if proxy_url is None:
            token = _ACTIVE_PROXY.set(None)
            try:
                yield None
            finally:
                _ACTIVE_PROXY.reset(token)
            return
        proxy_dict = parse_sidecar_proxy_url(proxy_url)
        token = _ACTIVE_PROXY.set(proxy_dict)
        try:
            yield self.proxy_ref
        finally:
            _ACTIVE_PROXY.reset(token)

    def resolve(self, secret_ref: str) -> dict[str, str]:
        if secret_ref != self.proxy_ref:
            raise FetchPolicyError(f"unknown sidecar proxy reference: {secret_ref}")
        proxy = _ACTIVE_PROXY.get()
        if proxy is None:
            raise FetchPolicyError("no proxy_url bound for sidecar request")
        return dict(proxy)


@dataclass(frozen=True)
class SidecarConfig:
    host: str = DEFAULT_SIDECAR_HOST
    port: int = DEFAULT_SIDECAR_PORT
    token: str | None = None
    idle_shutdown_seconds: float = DEFAULT_IDLE_SHUTDOWN_SECONDS


def resolve_sidecar_config(
    *,
    host: str | None = None,
    port: int | None = None,
    token: str | None = None,
    idle_shutdown_seconds: float | None = None,
    env: Mapping[str, str] | None = None,
) -> SidecarConfig:
    """Resolve sidecar runtime config from explicit args, environment, and defaults."""
    environ = os.environ if env is None else env

    raw_host = host if host is not None else environ.get("OMNISEARCH_SIDECAR_HOST")
    resolved_host = (raw_host if raw_host is not None else DEFAULT_SIDECAR_HOST).strip()
    if not resolved_host:
        raise ValueError("OMNISEARCH_SIDECAR_HOST must not be empty")

    if port is not None:
        resolved_port = int(port)
    elif (raw_port := environ.get("OMNISEARCH_SIDECAR_PORT")) not in (None, ""):
        try:
            resolved_port = int(raw_port)
        except ValueError as error:
            raise ValueError("OMNISEARCH_SIDECAR_PORT must be an integer") from error
    else:
        resolved_port = DEFAULT_SIDECAR_PORT
    if not 1 <= resolved_port <= 65535:
        raise ValueError("OMNISEARCH_SIDECAR_PORT must be between 1 and 65535")

    raw_token = token if token is not None else environ.get("OMNISEARCH_SIDECAR_TOKEN")
    resolved_token = raw_token if raw_token else None

    if idle_shutdown_seconds is not None:
        resolved_idle = float(idle_shutdown_seconds)
    elif (raw_idle := environ.get("OMNISEARCH_SIDECAR_IDLE_SECONDS")) not in (None, ""):
        try:
            resolved_idle = float(raw_idle)
        except ValueError as error:
            raise ValueError("OMNISEARCH_SIDECAR_IDLE_SECONDS must be a number") from error
    else:
        resolved_idle = DEFAULT_IDLE_SHUTDOWN_SECONDS
    if not math.isfinite(resolved_idle) or resolved_idle < 0:
        raise ValueError("OMNISEARCH_SIDECAR_IDLE_SECONDS must be a finite number >= 0")

    if not is_loopback_host(resolved_host) and not resolved_token:
        raise ValueError(
            "OMNISEARCH_SIDECAR_TOKEN is required when binding sidecar to a non-loopback host"
        )

    return SidecarConfig(
        host=resolved_host,
        port=resolved_port,
        token=resolved_token,
        idle_shutdown_seconds=resolved_idle,
    )


class SidecarFetchRequest(StrictModel):
    backend: SidecarBackendName
    mode: SidecarFetchMode = "chrome_managed"
    url: HttpUrl
    timeout_ms: int = Field(default=30_000, ge=1_000, le=180_000)
    max_bytes: int = Field(default=30 * 1024 * 1024, ge=1024, le=200 * 1024 * 1024)
    chrome_user_data_dir: str | None = None
    cdp_url: str | None = None
    cdp_new_context: bool = True
    proxy_url: str | None = Field(default=None, max_length=500)
    bypass_system_proxy: bool = False
    solve_cloudflare: bool = False
    block_ads: bool = True
    disable_resources: bool = False
    load_dom: bool = True
    network_idle: bool = False
    hide_canvas: bool = False
    block_webrtc: bool = False
    allow_webgl: bool = True
    pierce_shadow: bool = False
    headless: bool = True
    locale: str | None = Field(default=None, max_length=35)
    wait_selector: str | None = Field(default=None, max_length=1000)
    wait_after_load_ms: int = Field(default=0, ge=0, le=60_000)
    css_selector: str | None = Field(default=None, max_length=1000)
    main_content_only: bool = True
    retries: int = Field(default=1, ge=0, le=10)
    retry_delay_ms: int = Field(default=500, ge=0, le=60_000)

    @field_validator("proxy_url")
    @classmethod
    def validate_proxy_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parse_sidecar_proxy_url(value)
        return value.strip()


class SidecarInteractRequest(StrictModel):
    url: HttpUrl | None = None
    session_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9_-]{1,64}$",
    )
    backend: Literal["patchright"] = "patchright"
    actions: list[PageAction] = Field(default_factory=list, max_length=30)
    keep_session: bool = True
    close_session: bool = False
    timeout_ms: int = Field(default=30_000, ge=1_000, le=180_000)
    chrome_user_data_dir: str | None = None

    @model_validator(mode="after")
    def validate_target(self) -> SidecarInteractRequest:
        if self.url is None and not self.session_id:
            raise ValueError("either url or session_id is required")
        if self.session_id is not None and self.session_id.upper() in _WINDOWS_RESERVED_NAMES:
            raise ValueError("invalid interact session_id")
        return self


class SidecarInteractResponse(StrictModel):
    session_id: str
    backend: Literal["patchright"] = "patchright"
    final_url: HttpUrl
    title: str | None = None
    content_type: str | None = None
    html: str = ""
    text: str = ""
    action_outputs: list[dict[str, Any]] = Field(default_factory=list)


def _error_response(status_code: int, error_code: str, detail: Any) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error_code": error_code, "detail": detail},
    )


def _check_not_daily_chrome_profile(path: Path) -> None:
    validate_profile(
        FetchRequest(
            url="https://example.com",
            mode=FetchMode.CHROME_MANAGED,
            chrome_user_data_dir=str(path),
        )
    )


def _serialize_document(document: FetchedDocument) -> dict[str, Any]:
    raw_bytes = document.raw_bytes
    payload = document.model_dump(mode="json", exclude={"raw_bytes"})
    payload["raw_bytes"] = None
    payload["raw_bytes_b64"] = (
        base64.b64encode(raw_bytes).decode("ascii") if raw_bytes is not None else None
    )
    return payload


def _pool_stats(fetcher: Any) -> dict[str, Any]:
    if fetcher is None:
        return {}
    stats_fn = getattr(fetcher, "pool_stats", None)
    if callable(stats_fn):
        result = stats_fn()
        return dict(result) if isinstance(result, Mapping) else {}
    return {}


@dataclass
class SidecarState:
    settings: Settings
    config: SidecarConfig
    proxy_resolver: SidecarProxyResolver
    patchright: Any | None
    scrapling: Any | None
    camoufox: Any | None
    url_validator: UrlValidator = validate_public_url
    patchright_runner: Callable[..., Awaitable[Any]] | None = None
    clock: Callable[[], float] = monotonic
    on_idle_shutdown: Callable[[], Any] | None = None
    idle_check_interval_seconds: float | None = None
    uvicorn_server: Any | None = None
    interact_sessions: dict[str, InteractSession] = field(default_factory=dict)
    in_flight_requests: int = 0
    last_completed_at: float = 0.0
    idle_triggered: bool = False
    _fetchers_closed: bool = field(default=False, init=False, repr=False)
    _interact_lock: asyncio.Lock | None = field(default=None, init=False, repr=False)
    _interact_loop: asyncio.AbstractEventLoop | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.last_completed_at == 0.0:
            self.last_completed_at = self.clock()
        if self.idle_check_interval_seconds is None and self.config.idle_shutdown_seconds > 0:
            self.idle_check_interval_seconds = min(
                1.0, max(0.02, self.config.idle_shutdown_seconds / 4.0)
            )
        for fetcher in (self.patchright, self.scrapling, self.camoufox):
            if fetcher is not None and getattr(fetcher, "_secret_resolver", _SENTINEL) is None:
                fetcher._secret_resolver = self.proxy_resolver.resolve

    @property
    def token(self) -> str | None:
        return self.config.token

    @property
    def idle_shutdown_seconds(self) -> float:
        return self.config.idle_shutdown_seconds

    @property
    def chrome_profile_root(self) -> Path:
        return self.settings.chrome_user_data_dir

    @property
    def max_interact_sessions(self) -> int:
        return self.settings.browser_pool_max_sessions

    def ensure_interact_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._interact_loop is not loop or self._interact_lock is None:
            self._interact_loop = loop
            self._interact_lock = asyncio.Lock()
        return self._interact_lock

    def available_backends(self) -> list[str]:
        backends: list[str] = []
        if self.patchright is not None:
            backends.append("patchright_chrome")
        if self.scrapling is not None:
            backends.append("scrapling_chrome")
        if self.camoufox is not None:
            backends.append("camoufox")
        return backends

    def get_fetcher(self, backend: SidecarBackendName) -> Any | None:
        if backend == "patchright_chrome":
            return self.patchright
        if backend == "scrapling_chrome":
            return self.scrapling
        if backend == "camoufox":
            return self.camoufox
        return None

    def current_idle_seconds(self) -> float:
        if self.in_flight_requests > 0 or self.interact_sessions:
            return 0.0
        return max(0.0, self.clock() - self.last_completed_at)

    def default_profile_dir(self, url: str) -> str:
        host = (urlsplit(url).hostname or "default").lower()
        digest = hashlib.sha256(host.encode("utf-8")).hexdigest()[:16]
        return str((self.chrome_profile_root / "sidecar" / digest).resolve())

    async def aclose_resources(self) -> None:
        lock = self.ensure_interact_lock()
        async with lock:
            sessions = list(self.interact_sessions.values())
            self.interact_sessions.clear()
        for session in sessions:
            with suppress(Exception):
                await close_interact_entry(session, None)

        if self._fetchers_closed:
            return
        self._fetchers_closed = True
        for fetcher in (self.patchright, self.scrapling, self.camoufox):
            if fetcher is None:
                continue
            aclose = getattr(fetcher, "aclose", None)
            if callable(aclose):
                with suppress(Exception):
                    await aclose()

    async def check_idle_once(self) -> bool:
        if self.idle_shutdown_seconds <= 0 or self.idle_triggered:
            return False
        if self.in_flight_requests > 0 or self.interact_sessions:
            return False
        if (self.clock() - self.last_completed_at) < self.idle_shutdown_seconds:
            return False

        self.idle_triggered = True
        await self.aclose_resources()
        if self.uvicorn_server is not None:
            self.uvicorn_server.should_exit = True
        if self.on_idle_shutdown is not None:
            callback_result = self.on_idle_shutdown()
            if inspect.isawaitable(callback_result):
                await callback_result
        return True

    async def idle_monitor_loop(self) -> None:
        interval = self.idle_check_interval_seconds or 1.0
        while not self.idle_triggered:
            await asyncio.sleep(interval)
            if await self.check_idle_once():
                return


def _build_default_fetchers(
    settings: Settings,
    proxy_resolver: SidecarProxyResolver,
    *,
    camoufox_enabled: bool | None = None,
) -> tuple[PatchrightFetcher, ScraplingFetcher, CamoufoxFetcher | None]:
    patchright = PatchrightFetcher(
        channel=settings.patchright_channel,
        headless=settings.browser_headless,
        disable_gpu=settings.browser_disable_gpu,
        disable_background_downloads=settings.browser_disable_background_downloads,
        secret_resolver=proxy_resolver.resolve,
        pool_idle_seconds=settings.browser_pool_idle_seconds,
        pool_max_contexts=settings.browser_pool_max_sessions,
    )
    scrapling = ScraplingFetcher(
        secret_resolver=proxy_resolver.resolve,
        disable_gpu=settings.browser_disable_gpu,
        disable_background_downloads=settings.browser_disable_background_downloads,
        pool_idle_seconds=settings.browser_pool_idle_seconds,
        pool_max_sessions=settings.browser_pool_max_sessions,
    )
    should_enable_camoufox = (
        settings.camoufox_enabled if camoufox_enabled is None else camoufox_enabled
    )
    camoufox_python = settings.camoufox_python.expanduser().resolve()
    camoufox: CamoufoxFetcher | None = None
    if should_enable_camoufox and camoufox_python.is_file():
        camoufox = CamoufoxFetcher(
            camoufox_python,
            headless=settings.browser_headless,
            secret_resolver=proxy_resolver.resolve,
        )
    return patchright, scrapling, camoufox


def create_sidecar_app(
    *,
    settings: Settings | None = None,
    host: str | None = None,
    port: int | None = None,
    token: str | None = None,
    idle_shutdown_seconds: float | None = None,
    idle_check_interval_seconds: float | None = None,
    patchright_fetcher: Any = _SENTINEL,
    scrapling_fetcher: Any = _SENTINEL,
    camoufox_fetcher: Any = _SENTINEL,
    camoufox_enabled: bool | None = None,
    url_validator: UrlValidator = validate_public_url,
    patchright_runner: Callable[..., Awaitable[Any]] | None = None,
    clock: Callable[[], float] = monotonic,
    on_idle_shutdown: Callable[[], Any] | None = None,
    uvicorn_server: Any | None = None,
) -> FastAPI:
    resolved_settings = settings or get_settings()
    config = resolve_sidecar_config(
        host=host,
        port=port,
        token=token,
        idle_shutdown_seconds=idle_shutdown_seconds,
    )
    proxy_resolver = SidecarProxyResolver()
    default_patchright: Any = None
    default_scrapling: Any = None
    default_camoufox: Any = None
    if (
        patchright_fetcher is _SENTINEL
        or scrapling_fetcher is _SENTINEL
        or camoufox_fetcher is _SENTINEL
    ):
        default_patchright, default_scrapling, default_camoufox = _build_default_fetchers(
            resolved_settings,
            proxy_resolver,
            camoufox_enabled=camoufox_enabled,
        )

    state = SidecarState(
        settings=resolved_settings,
        config=config,
        proxy_resolver=proxy_resolver,
        patchright=(default_patchright if patchright_fetcher is _SENTINEL else patchright_fetcher),
        scrapling=(default_scrapling if scrapling_fetcher is _SENTINEL else scrapling_fetcher),
        camoufox=(default_camoufox if camoufox_fetcher is _SENTINEL else camoufox_fetcher),
        url_validator=url_validator,
        patchright_runner=patchright_runner,
        clock=clock,
        on_idle_shutdown=on_idle_shutdown,
        idle_check_interval_seconds=idle_check_interval_seconds,
        uvicorn_server=uvicorn_server,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        monitor_task: asyncio.Task[None] | None = None
        if state.idle_shutdown_seconds > 0:
            monitor_task = asyncio.create_task(state.idle_monitor_loop())
        try:
            yield
        finally:
            if monitor_task is not None and not monitor_task.done():
                monitor_task.cancel()
                with suppress(asyncio.CancelledError):
                    await monitor_task
            await state.aclose_resources()

    app = FastAPI(
        title="OmniSearch Stealth Browser Sidecar",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.sidecar = state

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_request: Request, exc: RequestValidationError):
        return _error_response(422, "VALIDATION_ERROR", jsonable_encoder(exc.errors()))

    @app.middleware("http")
    async def auth_and_activity_middleware(request: Request, call_next):
        if request.method == "GET" and request.url.path == "/health":
            return await call_next(request)

        expected = state.token
        provided = request.headers.get(SIDECAR_TOKEN_HEADER, "")
        if (
            not expected
            or not provided
            or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))
        ):
            return _error_response(
                401,
                "UNAUTHORIZED",
                f"valid {SIDECAR_TOKEN_HEADER} header is required",
            )
        if state.idle_triggered:
            return _error_response(503, "SIDECAR_SHUTTING_DOWN", "sidecar is shutting down")

        state.in_flight_requests += 1
        try:
            return await call_next(request)
        finally:
            state.in_flight_requests = max(0, state.in_flight_requests - 1)
            state.last_completed_at = state.clock()

    @app.get("/v1/ready")
    def ready() -> dict[str, bool]:
        return {"ready": True}

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "backends": state.available_backends(),
            "pool_stats": {
                "patchright": _pool_stats(state.patchright),
                "scrapling": _pool_stats(state.scrapling),
            },
            "active_interact_sessions": len(state.interact_sessions),
            "idle_seconds": state.current_idle_seconds(),
        }

    @app.post("/v1/fetch")
    async def fetch_url(command: SidecarFetchRequest):
        url_str = str(command.url)
        try:
            await state.url_validator(url_str)
        except UnsafeUrlError as error:
            return _error_response(422, "UNSAFE_URL", str(error))

        fetcher = state.get_fetcher(command.backend)
        if fetcher is None:
            return _error_response(
                503,
                "BACKEND_UNAVAILABLE",
                f"backend is unavailable: {command.backend}",
            )

        mode = FetchMode(command.mode)
        profile_dir = command.chrome_user_data_dir
        if mode is FetchMode.CHROME_MANAGED and profile_dir is None:
            profile_dir = state.default_profile_dir(url_str)

        try:
            with state.proxy_resolver.bind(command.proxy_url) as proxy_ref:
                fetch_req = FetchRequest(
                    url=command.url,
                    mode=mode,
                    timeout_ms=command.timeout_ms,
                    max_bytes=command.max_bytes,
                    chrome_user_data_dir=profile_dir,
                    cdp_url=command.cdp_url,
                    cdp_new_context=command.cdp_new_context,
                    proxy_secret_ref=proxy_ref,
                    bypass_system_proxy=command.bypass_system_proxy,
                    solve_cloudflare=command.solve_cloudflare,
                    block_ads=command.block_ads,
                    disable_resources=command.disable_resources,
                    load_dom=command.load_dom,
                    network_idle=command.network_idle,
                    hide_canvas=command.hide_canvas,
                    block_webrtc=command.block_webrtc,
                    allow_webgl=command.allow_webgl,
                    pierce_shadow=command.pierce_shadow,
                    headless=command.headless,
                    locale=command.locale,
                    wait_selector=command.wait_selector,
                    wait_after_load_ms=command.wait_after_load_ms,
                    css_selector=command.css_selector,
                    main_content_only=command.main_content_only,
                    retries=command.retries,
                    retry_delay_ms=command.retry_delay_ms,
                )
                validate_profile(fetch_req)
                document = await fetcher.fetch(fetch_req)
            await state.url_validator(str(document.final_url))
        except UnsafeUrlError as error:
            return _error_response(422, "UNSAFE_URL", str(error))
        except (StealthBrowserUnavailable, ScraplingUnavailable) as error:
            return _error_response(503, "BACKEND_UNAVAILABLE", str(error))
        except FetchPolicyError as error:
            return _error_response(403, "FETCH_POLICY_ERROR", str(error))
        except (ValidationError, ValueError) as error:
            return _error_response(422, "INVALID_REQUEST", str(error))
        except TimeoutError as error:
            return _error_response(502, "FETCH_TIMEOUT", str(error) or "fetch timed out")
        except Exception as error:
            return _error_response(502, "FETCH_FAILED", str(error) or type(error).__name__)

        return JSONResponse(status_code=200, content=_serialize_document(document))

    @app.post("/v1/interact", response_model=SidecarInteractResponse)
    async def interact(command: SidecarInteractRequest):
        lock = state.ensure_interact_lock()
        async with lock:
            url_str = str(command.url) if command.url is not None else None
            if url_str is not None:
                try:
                    await state.url_validator(url_str)
                except UnsafeUrlError as error:
                    return _error_response(422, "UNSAFE_URL", str(error))

            existing = (
                state.interact_sessions.get(command.session_id) if command.session_id else None
            )
            if command.session_id and existing is None and url_str is None:
                return _error_response(
                    404,
                    "SESSION_NOT_FOUND",
                    f"interact session not found: {command.session_id}",
                )

            session_id = command.session_id or uuid4().hex[:16]
            profile_root = (
                Path(command.chrome_user_data_dir)
                if command.chrome_user_data_dir
                else state.chrome_profile_root
            )
            try:
                _check_not_daily_chrome_profile(profile_root)
                resolve_interact_profile_dir(profile_root, session_id)
            except FetchPolicyError as error:
                return _error_response(403, "FETCH_POLICY_ERROR", str(error))
            except ValueError as error:
                return _error_response(422, "INVALID_REQUEST", str(error))

            action_dicts = [action.model_dump(mode="json") for action in command.actions]
            should_keep = command.keep_session and not command.close_session
            if existing is None and should_keep:
                await evict_oldest_session(
                    state.interact_sessions, state.max_interact_sessions, None
                )

            live_patchright: InteractSession | None = None
            try:
                if state.patchright_runner is not None:
                    result = await state.patchright_runner(
                        session_id=session_id,
                        existing=existing,
                        chrome_profile_root=profile_root,
                        headless=state.settings.browser_headless,
                        patchright_channel=state.settings.patchright_channel,
                        url=url_str,
                        actions=action_dicts,
                        timeout_ms=command.timeout_ms,
                        keep_session=command.keep_session,
                        close_session=command.close_session,
                        url_validator=state.url_validator,
                        disable_gpu=state.settings.browser_disable_gpu,
                        disable_background_downloads=(
                            state.settings.browser_disable_background_downloads
                        ),
                    )
                    if isinstance(result, tuple):
                        payload, live_patchright = result
                    else:
                        payload = result
                        live_patchright = existing or InteractSession(
                            session_id=session_id,
                            backend="patchright",
                            last_url=url_str or "",
                        )
                else:
                    payload, live_patchright = await run_patchright_session(
                        session_id=session_id,
                        existing=existing,
                        chrome_profile_root=profile_root,
                        headless=state.settings.browser_headless,
                        patchright_channel=state.settings.patchright_channel,
                        url=url_str,
                        actions=action_dicts,
                        timeout_ms=command.timeout_ms,
                        url_validator=state.url_validator,
                        disable_gpu=state.settings.browser_disable_gpu,
                        disable_background_downloads=(
                            state.settings.browser_disable_background_downloads
                        ),
                    )
            except UnsafeUrlError as error:
                await cleanup_unsafe_session(
                    sessions=state.interact_sessions,
                    session_id=session_id,
                    existing=existing,
                    live_patchright=live_patchright,
                    ego_task_space_id=None,
                    ego_fetcher=None,
                )
                return _error_response(422, "UNSAFE_URL", str(error))
            except StealthBrowserUnavailable as error:
                return _error_response(503, "BACKEND_UNAVAILABLE", str(error))
            except FetchPolicyError as error:
                return _error_response(403, "FETCH_POLICY_ERROR", str(error))
            except ValueError as error:
                return _error_response(422, "INVALID_REQUEST", str(error))
            except TimeoutError as error:
                return _error_response(502, "INTERACT_TIMEOUT", str(error) or "interact timed out")
            except Exception as error:
                return _error_response(502, "INTERACT_FAILED", str(error) or type(error).__name__)

            try:
                final_url = str(
                    payload.get("finalUrl")
                    or payload.get("final_url")
                    or (url_str if url_str is not None else (existing.last_url if existing else ""))
                )
                await state.url_validator(final_url)
                await finalize_session_state(
                    sessions=state.interact_sessions,
                    max_sessions=state.max_interact_sessions,
                    ego_fetcher=None,
                    session_id=session_id,
                    backend="patchright",
                    final_url=final_url,
                    payload=payload,
                    existing=existing,
                    live_patchright=live_patchright,
                    should_keep=should_keep,
                )
            except UnsafeUrlError as error:
                await cleanup_unsafe_session(
                    sessions=state.interact_sessions,
                    session_id=session_id,
                    existing=existing,
                    live_patchright=live_patchright,
                    ego_task_space_id=None,
                    ego_fetcher=None,
                )
                return _error_response(422, "UNSAFE_URL", str(error))
            except BaseException:
                await cleanup_failed_new_session(
                    sessions=state.interact_sessions,
                    session_id=session_id,
                    existing=existing,
                    backend="patchright",
                    payload=payload,
                    live_patchright=live_patchright,
                    ego_fetcher=None,
                )
                raise

            return SidecarInteractResponse(
                session_id=session_id,
                backend="patchright",
                final_url=final_url,
                title=payload.get("title"),
                content_type=(
                    payload.get("contentType")
                    or payload.get("content_type")
                    or "text/html"
                ),
                html=str(payload.get("html") or ""),
                text=str(payload.get("text") or ""),
                action_outputs=list(
                    payload.get("actionOutputs") or payload.get("action_outputs") or []
                ),
            )

    @app.delete("/v1/interact/{session_id}")
    async def delete_interact_session(session_id: str) -> dict[str, Any]:
        lock = state.ensure_interact_lock()
        async with lock:
            session = state.interact_sessions.pop(session_id, None)
            if session is None:
                return {"session_id": session_id, "closed": False}
            await close_interact_entry(session, None)
            return {"session_id": session_id, "closed": True}

    return app


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="omnisearch-sidecar")
    root.add_argument("--host", default=None)
    root.add_argument("--port", type=int, default=None)
    root.add_argument("--idle-shutdown-seconds", type=float, default=None)
    root.add_argument("--token", default=None)
    return root


def run(argv: list[str] | None = None) -> None:
    args = parser().parse_args(argv)
    config = resolve_sidecar_config(
        host=args.host,
        port=args.port,
        token=args.token,
        idle_shutdown_seconds=args.idle_shutdown_seconds,
    )
    settings = get_settings()
    app = create_sidecar_app(
        settings=settings,
        host=config.host,
        port=config.port,
        token=config.token,
        idle_shutdown_seconds=config.idle_shutdown_seconds,
    )
    uvicorn_config = uvicorn.Config(
        app,
        host=config.host,
        port=config.port,
        log_level=settings.log_level.lower(),
    )
    server = uvicorn.Server(uvicorn_config)
    app.state.sidecar.uvicorn_server = server
    asyncio.run(server.serve())


if __name__ == "__main__":
    run()
