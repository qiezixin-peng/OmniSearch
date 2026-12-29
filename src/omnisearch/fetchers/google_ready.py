"""Finish a Google results fetch without waiting for unrelated subresources."""

import asyncio
from typing import Any
from urllib.parse import parse_qs, urlsplit

from omnisearch.fetchers.models import FetchRequest

_HOSTS = {"www.google.com", "www.google.co.jp"}


async def _snapshot(ready: asyncio.Future, settle_ms: int) -> Any:
    page, response = await ready
    if response.status == 200:
        # Only actual organic links qualify. An empty container, consent page
        # or navigation in progress must never be accepted as a search result.
        links = page.locator("a[href] h3")
        await links.first.wait_for(state="attached")
        await asyncio.sleep(max(settle_ms, 400) / 1000)
        if await links.count() < 2:
            return None
    current, original = urlsplit(page.url), urlsplit(response.url)
    if (
        current.scheme != original.scheme
        or current.netloc != original.netloc
        or current.path != original.path
        or parse_qs(current.query).get("q") != parse_qs(original.query).get("q")
    ):
        return None
    from scrapling.engines.toolbelt.convertor import ResponseFactory

    snapshot = await ResponseFactory.from_async_playwright_response(
        page, response, response, {}, collect_history=False
    )
    return snapshot if snapshot.html_content and page.url == current.geturl() else None


async def fetch_until_ready(session: Any, request: FetchRequest, options: dict[str, Any]) -> Any:
    """Use the normal Scrapling response if the document is not ready first."""
    url = str(request.url)
    if not (
        request.disable_resources
        and request.url.host in _HOSTS
        and request.url.path == "/search"
        and request.wait_selector
        and "a h3" in request.wait_selector
        and not request.network_idle
        and not request.record_requests
    ):
        return await session.fetch(url, **options)

    ready = asyncio.get_running_loop().create_future()

    async def setup(page: Any) -> None:
        main = None

        def response_seen(response: Any) -> None:
            nonlocal main
            if response.request.is_navigation_request() and response.frame == page.main_frame:
                main = response

        def dom_ready(*_: Any) -> None:
            if main is None or ready.done():
                return
            dest = urlsplit(main.url)
            if dest.hostname in _HOSTS and (
                (dest.path == "/search" and main.status == 200) or main.status in (403, 429)
            ):
                ready.set_result((page, main))

        page.on("response", response_seen)
        page.on("domcontentloaded", dom_ready)

    normal = asyncio.create_task(session.fetch(url, page_setup=setup, **options))
    early = asyncio.create_task(_snapshot(ready, request.wait_after_load_ms))
    try:
        done, _ = await asyncio.wait((normal, early), return_when=asyncio.FIRST_COMPLETED)
        if normal in done:
            return normal.result()
        try:
            result = early.result()
        except Exception:
            # A navigation can invalidate the snapshot. Keep the original
            # browser request and its deadline, without a second navigation.
            result = None
        return result if result is not None else await normal
    finally:
        for task in (normal, early):
            if not task.done():
                task.cancel()
        await asyncio.gather(normal, early, return_exceptions=True)
