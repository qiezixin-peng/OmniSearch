from __future__ import annotations

import re
import shutil
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from omnisearch.security import UnsafeUrlError

_SESSION_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,64}\Z")
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
UrlValidator = Callable[[str], Awaitable[None]]


@dataclass
class _RouteGuard:
    last_error: UnsafeUrlError | None = None
    observed_nav_urls: list[str] = field(default_factory=list)


@dataclass
class InteractSession:
    """Live browser interaction session managed by PageInteractionService."""

    session_id: str
    backend: Literal["ego", "patchright"]
    last_url: str
    ego_task_space_id: int | None = None
    profile_dir: Path | None = None
    manager: Any = None
    context: Any = None
    page: Any = None
    route_guard: _RouteGuard | None = None


def resolve_interact_profile_dir(chrome_profile_root: Path, session_id: str) -> Path:
    """Resolve and strictly confine a Patchright interaction profile path."""
    if not _SESSION_ID_RE.fullmatch(session_id) or session_id.upper() in _WINDOWS_RESERVED_NAMES:
        raise ValueError("session_id must match ^[A-Za-z0-9_-]{1,64}$")
    base = (Path(chrome_profile_root).expanduser() / "interact").resolve()
    profile_dir = (base / session_id).resolve()
    if profile_dir == base or not profile_dir.is_relative_to(base):
        raise ValueError("invalid interact profile directory")
    return profile_dir


async def close_interact_entry(
    session: InteractSession,
    ego_fetcher: Any,
) -> None:
    """Best-effort teardown of an Ego TaskSpace or Patchright browser context."""
    if session.backend == "ego" and session.ego_task_space_id is not None:
        with suppress(Exception):
            await ego_fetcher.interact(
                url=None,
                actions=[],
                ego_task_space_id=session.ego_task_space_id,
                keep_session=False,
                close_session=True,
            )
    if session.context is not None:
        with suppress(Exception):
            await session.context.close()
    if session.manager is not None:
        with suppress(Exception):
            await session.manager.__aexit__(None, None, None)
    if session.profile_dir is not None:
        shutil.rmtree(session.profile_dir, ignore_errors=True)


def _install_route_guard(
    page: Any,
    guard: _RouteGuard,
    url_validator: UrlValidator,
) -> Callable[[Any], Awaitable[None]]:
    async def _handle_route(route: Any) -> None:
        req = route.request
        req_url = str(getattr(req, "url", "") or "")
        is_nav_attr = getattr(req, "is_navigation_request", False)
        is_nav = bool(is_nav_attr() if callable(is_nav_attr) else is_nav_attr)
        resource_type = str(getattr(req, "resource_type", "") or "")
        if req_url == "about:blank" or (
            req_url.startswith(("data:", "blob:")) and not is_nav
        ):
            await route.continue_()
            return
        try:
            await url_validator(req_url)
        except UnsafeUrlError as error:
            if is_nav or resource_type == "document":
                guard.last_error = error
            await route.abort("blockedbyclient")
            return
        await route.continue_()

    return _handle_route


def _attach_request_observer(target: Any, guard: _RouteGuard) -> None:
    on_method = getattr(target, "on", None)
    if not callable(on_method):
        return

    def _on_request(req: Any) -> None:
        is_nav_attr = getattr(req, "is_navigation_request", False)
        is_nav = bool(is_nav_attr() if callable(is_nav_attr) else is_nav_attr)
        resource_type = str(getattr(req, "resource_type", "") or "")
        if not (is_nav or resource_type == "document"):
            return
        req_url = str(getattr(req, "url", "") or "")
        if req_url:
            guard.observed_nav_urls.append(req_url)

    on_method("request", _on_request)


async def _assert_page_safe(
    page: Any,
    guard: _RouteGuard | None,
    url_validator: UrlValidator,
) -> None:
    if guard is not None:
        if guard.last_error is not None:
            raise guard.last_error
        while guard.observed_nav_urls:
            seen_url = guard.observed_nav_urls.pop(0)
            if seen_url and seen_url != "about:blank":
                await url_validator(seen_url)
    current_url = str(getattr(page, "url", "") or "")
    if current_url and current_url != "about:blank":
        await url_validator(current_url)


async def _run_page_action(
    page: Any,
    action: dict[str, Any],
    index: int,
    guard: _RouteGuard | None,
    url_validator: UrlValidator,
) -> dict[str, Any]:
    act_type = action["type"]
    act_timeout = int(action.get("timeout_ms") or 10_000)
    if act_type == "click":
        await page.click(action["selector"], timeout=act_timeout)
        output: dict[str, Any] = {"index": index, "type": "click", "status": "ok"}
    elif act_type == "fill":
        await page.fill(action["selector"], action.get("value") or "", timeout=act_timeout)
        output = {"index": index, "type": "fill", "status": "ok"}
    elif act_type == "press":
        if action.get("selector"):
            await page.press(action["selector"], action["value"], timeout=act_timeout)
        else:
            await page.keyboard.press(action["value"])
        output = {"index": index, "type": "press", "status": "ok"}
    elif act_type == "wait_selector":
        await page.wait_for_selector(action["selector"], timeout=act_timeout)
        output = {"index": index, "type": "wait_selector", "status": "ok"}
    elif act_type == "wait_ms":
        await page.wait_for_timeout(act_timeout)
        output = {"index": index, "type": "wait_ms", "status": "ok"}
    elif act_type == "scroll":
        dy = int(action.get("delta_y") or 600)
        await page.evaluate("(delta) => window.scrollBy(0, delta)", dy)
        output = {"index": index, "type": "scroll", "status": "ok"}
    elif act_type == "evaluate_text":
        await _assert_page_safe(page, guard, url_validator)
        extracted = await page.evaluate(
            "(sel) => document.querySelector(sel)?.innerText ?? ''",
            action["selector"],
        )
        output = {
            "index": index,
            "type": "evaluate_text",
            "status": "ok",
            "text": extracted,
        }
    else:
        raise ValueError(f"unsupported page action: {act_type}")
    await _assert_page_safe(page, guard, url_validator)
    return output


async def run_patchright_session(
    *,
    session_id: str,
    existing: InteractSession | None,
    chrome_profile_root: Path,
    headless: bool,
    patchright_channel: str,
    url: str | None,
    actions: list[dict[str, Any]],
    timeout_ms: int,
    url_validator: UrlValidator,
    playwright_factory: Any | None = None,
) -> tuple[dict[str, Any], InteractSession]:
    """Execute actions in an isolated Patchright context with live SSRF interception."""
    if playwright_factory is None:
        from patchright.async_api import async_playwright

        playwright_factory = async_playwright

    created_new = existing is None or existing.page is None
    session = existing
    if created_new:
        profile_dir = resolve_interact_profile_dir(chrome_profile_root, session_id)
        profile_dir.mkdir(parents=True, exist_ok=True)
        manager = playwright_factory()
        playwright = await manager.__aenter__()
        context = None
        try:
            launch_args = [
                "--disable-component-update",
                "--disable-background-networking",
                "--disable-features=OptimizationHints,OptimizationGuideModelDownloading,Translate",
                "--disk-cache-size=33554432",
            ]
            if headless:
                launch_args.extend(["--disable-gpu", "--disable-software-rasterizer"])
            context = await playwright.chromium.launch_persistent_context(
                str(profile_dir),
                channel=patchright_channel,
                headless=headless,
                args=launch_args,
            )
            page = context.pages[0] if context.pages else await context.new_page()
            guard = _RouteGuard()
            handler = _install_route_guard(page, guard, url_validator)
            if callable(getattr(context, "route", None)):
                await context.route("**/*", handler)
                _attach_request_observer(context, guard)
            else:
                await page.route("**/*", handler)
                _attach_request_observer(page, guard)
        except BaseException:
            if context is not None:
                with suppress(Exception):
                    await context.close()
            with suppress(Exception):
                await manager.__aexit__(None, None, None)
            raise
        session = InteractSession(
            session_id=session_id,
            backend="patchright",
            last_url=url or "",
            profile_dir=profile_dir,
            manager=manager,
            context=context,
            page=page,
            route_guard=guard,
        )

    assert session is not None
    page = session.page
    outputs: list[dict[str, Any]] = []
    try:
        if url is None:
            await _assert_page_safe(page, session.route_guard, url_validator)
        if session.route_guard is not None:
            session.route_guard.last_error = None
            session.route_guard.observed_nav_urls.clear()
        if url is not None:
            await url_validator(url)
            await page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
            await _assert_page_safe(page, session.route_guard, url_validator)
        for idx, action in enumerate(actions):
            outputs.append(
                await _run_page_action(
                    page, action, idx, session.route_guard, url_validator
                )
            )
        await _assert_page_safe(page, session.route_guard, url_validator)
        content = await page.evaluate(
            "() => ({"
            "finalUrl: location.href,"
            "title: document.title,"
            "contentType: document.contentType,"
            "html: document.documentElement?.outerHTML ?? '',"
            "text: (document.querySelector('main, article') ?? document.body)?.innerText ?? ''"
            "})"
        )
        final_url = str(content.get("finalUrl") or url or session.last_url)
        await url_validator(final_url)
        if session.route_guard is not None and session.route_guard.last_error is not None:
            raise session.route_guard.last_error
        return {**content, "actionOutputs": outputs}, session
    except BaseException as error:
        effective: BaseException = error
        if (
            session.route_guard is not None
            and session.route_guard.last_error is not None
            and not isinstance(error, UnsafeUrlError)
        ):
            effective = session.route_guard.last_error
        if created_new:
            if session.context is not None:
                with suppress(Exception):
                    await session.context.close()
            if session.manager is not None:
                with suppress(Exception):
                    await session.manager.__aexit__(None, None, None)
        raise effective from error


async def evict_oldest_session(
    sessions: dict[str, InteractSession],
    max_sessions: int,
    ego_fetcher: Any,
) -> None:
    """Evict oldest active sessions before launching beyond max_sessions."""
    if max_sessions < 1:
        return
    while len(sessions) >= max_sessions:
        oldest_key = next(iter(sessions))
        await close_interact_entry(sessions.pop(oldest_key), ego_fetcher)


async def cleanup_unsafe_session(
    *,
    sessions: dict[str, InteractSession],
    session_id: str,
    existing: InteractSession | None,
    live_patchright: InteractSession | None,
    ego_task_space_id: int | None,
    ego_fetcher: Any,
) -> None:
    """Close and evict any session state created around a blocked unsafe URL."""
    popped = sessions.pop(session_id, None)
    closed_targets: set[int] = set()
    for entry in (popped, existing, live_patchright):
        if entry is not None and id(entry) not in closed_targets:
            closed_targets.add(id(entry))
            await close_interact_entry(entry, ego_fetcher)
    if ego_task_space_id is not None:
        already_closed_ego = any(
            entry is not None
            and entry.backend == "ego"
            and entry.ego_task_space_id == ego_task_space_id
            for entry in (popped, existing)
        )
        if not already_closed_ego:
            await close_interact_entry(
                InteractSession(
                    session_id=session_id,
                    backend="ego",
                    last_url="",
                    ego_task_space_id=ego_task_space_id,
                ),
                ego_fetcher,
            )


async def finalize_session_state(
    *,
    sessions: dict[str, InteractSession],
    max_sessions: int,
    ego_fetcher: Any,
    session_id: str,
    backend: Literal["ego", "patchright"],
    final_url: str,
    payload: dict[str, Any],
    existing: InteractSession | None,
    live_patchright: InteractSession | None,
    should_keep: bool,
) -> None:
    """Commit kept session or close single-turn resources after extraction."""
    if should_keep:
        if existing is None:
            await evict_oldest_session(sessions, max_sessions, ego_fetcher)
        if backend == "ego":
            sessions[session_id] = InteractSession(
                session_id=session_id,
                backend="ego",
                last_url=final_url,
                ego_task_space_id=payload.get("taskSpaceId"),
            )
        elif live_patchright is not None:
            live_patchright.last_url = final_url
            sessions[session_id] = live_patchright
        return

    popped = sessions.pop(session_id, None)
    if popped is not None:
        await close_interact_entry(popped, ego_fetcher)
    if live_patchright is not None and live_patchright is not popped:
        await close_interact_entry(live_patchright, ego_fetcher)
    if (
        backend == "ego"
        and not payload.get("closedInScript", True)
        and payload.get("taskSpaceId") is not None
        and (popped is None or popped.ego_task_space_id != payload.get("taskSpaceId"))
    ):
        await close_interact_entry(
            InteractSession(
                session_id=session_id,
                backend="ego",
                last_url=final_url,
                ego_task_space_id=payload.get("taskSpaceId"),
            ),
            ego_fetcher,
        )


async def cleanup_failed_new_session(
    *,
    sessions: dict[str, InteractSession],
    session_id: str,
    existing: InteractSession | None,
    backend: Literal["ego", "patchright"],
    payload: dict[str, Any],
    live_patchright: InteractSession | None,
    ego_fetcher: Any,
) -> None:
    """Release newly allocated session resources if post-backend extraction fails."""
    if existing is not None:
        return
    if live_patchright is not None and live_patchright is not sessions.get(session_id):
        await close_interact_entry(live_patchright, ego_fetcher)
    if (
        backend == "ego"
        and not payload.get("closedInScript", True)
        and payload.get("taskSpaceId") is not None
        and session_id not in sessions
    ):
        await close_interact_entry(
            InteractSession(
                session_id=session_id,
                backend="ego",
                last_url="",
                ego_task_space_id=payload.get("taskSpaceId"),
            ),
            ego_fetcher,
        )
