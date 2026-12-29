import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from omnisearch.fetchers.base import FetchPolicyError
from omnisearch.fetchers.models import FetchedDocument, FetchMode, FetchRequest

BLOAT_PREVENTION_CHROMIUM_FLAGS = (
    "--disable-component-update",
    "--disable-background-networking",
    (
        "--disable-features=OptimizationHints,OptimizationGuideModelDownloading,"
        "OptimizationHintsFetching,OptimizationTargetPrediction,"
        "OptimizationGuideOnDeviceModel,Translate,MediaRouter"
    ),
    "--disk-cache-size=33554432",
    "--media-cache-size=8388608",
)

UNSAFE_CHROMIUM_FLAGS = frozenset(
    {
        "--ignore-gpu-blocklist",
        "--run-all-compositor-stages-before-draw",
        "--disable-layer-tree-host-memory-pressure",
        "--disable-partial-raster",
        "--disable-checker-imaging",
        "--enable-surface-synchronization",
        "--disable-new-content-rendering-timeout",
    }
)


def sanitize_browser_args(
    args: Sequence[str],
    *,
    disable_gpu: bool,
    disable_background_downloads: bool = False,
) -> list[str]:
    sanitized = [flag for flag in args if flag not in UNSAFE_CHROMIUM_FLAGS]
    if disable_gpu and "--disable-gpu" not in sanitized:
        sanitized.append("--disable-gpu")
    if disable_background_downloads:
        for flag in BLOAT_PREVENTION_CHROMIUM_FLAGS:
            if flag not in sanitized:
                sanitized.append(flag)
    return sanitized


def _blocked_domains(request: FetchRequest) -> set[str]:
    domains = set(request.blocked_domains)
    # Scrapling waits for the load event even with load_dom=False. A video
    # iframe can hold it open long after the organic results are available.
    if (
        request.disable_resources
        and request.url.host in {"www.google.co.jp", "www.google.com"}
        and request.url.path == "/search"
    ):
        domains.update(("youtube.com", "youtube-nocookie.com"))
    return domains


def build_browser_options(
    request: FetchRequest, proxy: Any, *, session_defaults: bool = False
) -> dict[str, Any]:
    options: dict[str, Any] = {
        "timeout": request.timeout_ms,
        "locale": request.locale,
        "proxy": proxy,
        # Scrapling's browser engine requires at least one attempt, while
        # OmniSearch uses zero to disable backend-level *extra* retries.
        "retries": max(1, request.retries),
        "retry_delay": request.retry_delay_ms / 1000,
        "solve_cloudflare": request.solve_cloudflare,
        "block_ads": request.block_ads,
        "disable_resources": request.disable_resources,
        "network_idle": request.network_idle,
        "hide_canvas": request.hide_canvas,
        "block_webrtc": request.block_webrtc,
        "allow_webgl": request.allow_webgl,
        "pierce_shadow": request.pierce_shadow,
        "headless": request.headless,
        "dns_over_https": request.dns_over_https,
        "wait_selector": request.wait_selector,
        "wait": request.wait_after_load_ms,
        "record_requests": request.record_requests,
        "max_recorded_requests": request.max_recorded_requests,
        "additional_args": {"device_scale_factor": 1},
    }
    if request.load_dom is False:
        options["load_dom"] = False
    # A persistent profile can only be opened once. Supply filters on each
    # fetch so later pages never inherit the first request's blocked domains.
    if not session_defaults and (domains := _blocked_domains(request)):
        options["blocked_domains"] = domains
    return options


def build_session_fetch_kwargs(request: FetchRequest) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "timeout": request.timeout_ms,
        "solve_cloudflare": request.solve_cloudflare,
        "disable_resources": request.disable_resources,
        "network_idle": request.network_idle,
        "pierce_shadow": request.pierce_shadow,
        "wait_selector": request.wait_selector,
        "wait": request.wait_after_load_ms,
    }
    if request.load_dom is False:
        kwargs["load_dom"] = False
    if domains := _blocked_domains(request):
        kwargs["blocked_domains"] = domains
    return kwargs


def build_session_key(request: FetchRequest, proxy: Any) -> tuple[Any, ...]:
    profile = str(Path(request.chrome_user_data_dir or "").expanduser().resolve())
    proxy_key = json.dumps(proxy, sort_keys=True) if proxy is not None else ""
    return (
        profile,
        proxy_key,
        request.locale or "",
        bool(request.headless),
        bool(request.hide_canvas),
        bool(request.block_webrtc),
        bool(request.allow_webgl),
        bool(request.dns_over_https),
        bool(request.block_ads),
        bool(request.record_requests),
        int(request.max_recorded_requests),
        max(1, int(request.retries)),
    )


def response_to_document(request: FetchRequest, response: Any) -> FetchedDocument:
    headers = dict(getattr(response, "headers", {}) or {})
    content_type = headers.get("content-type") or headers.get("Content-Type")
    markdown = response.markdown(
        css_selector=request.css_selector,
        main_content_only=request.main_content_only,
    )
    html = getattr(response, "html_content", None)
    if html is not None and not isinstance(html, str):
        html = str(html)
    return FetchedDocument(
        url=request.url,
        final_url=str(getattr(response, "url", request.url)),
        mode=request.mode,
        status_code=int(getattr(response, "status", 0)),
        content_type=content_type,
        markdown=markdown,
        raw_html=html,
        metadata={
            "engine": "scrapling",
            "solve_cloudflare": request.solve_cloudflare,
            "proxy_used": request.proxy_secret_ref is not None,
            "pierce_shadow": request.pierce_shadow,
            "record_requests": request.record_requests,
            "max_recorded_requests": request.max_recorded_requests,
        },
    )


def http_proxy_options(proxy: Any) -> dict[str, Any]:
    """Translate Playwright proxy dictionaries for Scrapling's HTTP engine."""
    if not isinstance(proxy, dict):
        return {"proxy": proxy}
    server = proxy.get("server")
    if not isinstance(server, str) or not server:
        raise FetchPolicyError("a resolved HTTP proxy requires a server URL")
    options: dict[str, Any] = {"proxy": server}
    username = proxy.get("username")
    password = proxy.get("password")
    if username is not None or password is not None:
        options["proxy_auth"] = (str(username or ""), str(password or ""))
    return options


def validate_profile(request: FetchRequest) -> None:
    if request.mode is not FetchMode.CHROME_MANAGED:
        return
    path = Path(request.chrome_user_data_dir or "").expanduser().resolve()
    normalized = str(path).replace("/", "\\").lower().rstrip("\\")
    if normalized.endswith("\\google\\chrome\\user data"):
        raise FetchPolicyError("the daily Chrome User Data directory is not allowed")
