from collections.abc import Sequence
from pathlib import Path
from typing import Any

from omnisearch.fetchers.base import FetchPolicyError
from omnisearch.fetchers.models import FetchedDocument, FetchMode, FetchRequest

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


def sanitize_browser_args(args: Sequence[str], *, disable_gpu: bool) -> list[str]:
    sanitized = [flag for flag in args if flag not in UNSAFE_CHROMIUM_FLAGS]
    if disable_gpu and "--disable-gpu" not in sanitized:
        sanitized.append("--disable-gpu")
    return sanitized


def build_browser_options(request: FetchRequest, proxy: Any) -> dict[str, Any]:
    return {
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


def build_session_fetch_kwargs(request: FetchRequest) -> dict[str, Any]:
    return {
        "timeout": request.timeout_ms,
        "solve_cloudflare": request.solve_cloudflare,
        "disable_resources": request.disable_resources,
        "network_idle": request.network_idle,
        "pierce_shadow": request.pierce_shadow,
        "wait_selector": request.wait_selector,
        "wait": request.wait_after_load_ms,
    }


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
