import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from omnisearch.fetchers.google_ready import fetch_until_ready
from omnisearch.fetchers.models import FetchMode, FetchRequest


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 429])
async def test_complete_document_beats_stalled_load(tmp_path, monkeypatch, status):
    url = "https://www.google.com/search?q=test"
    request = FetchRequest(
        url=url,
        mode=FetchMode.CHROME_MANAGED,
        chrome_user_data_dir=str(tmp_path),
        disable_resources=True,
        wait_selector="a h3, #search",
    )
    events = {}
    page = Mock(url=url + "&extra=1")
    page.on.side_effect = events.__setitem__
    page.locator.return_value.first.wait_for = AsyncMock()
    page.locator.return_value.count = AsyncMock(return_value=3)
    response = Mock(url=url, status=status, frame=page.main_frame)
    response.request.is_navigation_request.return_value = True
    snapshot = SimpleNamespace(html_content="<html>result</html>")
    factory = SimpleNamespace(from_async_playwright_response=AsyncMock(return_value=snapshot))
    import sys

    monkeypatch.setitem(
        sys.modules,
        "scrapling.engines.toolbelt.convertor",
        SimpleNamespace(ResponseFactory=factory),
    )
    closed = asyncio.Event()

    async def fetch(target, page_setup):
        await page_setup(page)
        events["response"](response)
        events["domcontentloaded"](page)
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    async with asyncio.timeout(3):
        result = await fetch_until_ready(SimpleNamespace(fetch=fetch), request, {})
    assert result is snapshot
    assert closed.is_set()
    assert page.locator.called == (status == 200)


@pytest.mark.asyncio
async def test_fast_normal_response_and_parent_cancellation(tmp_path):
    request = FetchRequest(
        url="https://www.google.co.jp/search?q=test",
        mode=FetchMode.CHROME_MANAGED,
        chrome_user_data_dir=str(tmp_path),
        disable_resources=True,
        wait_selector="a h3",
    )
    session = SimpleNamespace(fetch=AsyncMock(return_value="normal"))
    assert await fetch_until_ready(session, request, {}) == "normal"
    session.fetch.assert_awaited_once()
    stopped = asyncio.Event()

    async def stall(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):
            await fetch_until_ready(SimpleNamespace(fetch=stall), request, {})
    assert stopped.is_set()
