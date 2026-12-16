import asyncio
import os
import subprocess
from contextlib import asynccontextmanager

import pytest

from omnisearch.fetchers import (
    CamoufoxFetcher,
    FetchMode,
    FetchRequest,
    PatchrightFetcher,
    StealthBrowserUnavailable,
)
from omnisearch.fetchers.scrapling_options import BLOAT_PREVENTION_CHROMIUM_FLAGS
from omnisearch.fetchers.stealth import _subprocess_options


def test_camoufox_bridge_process_is_hidden_on_windows() -> None:
    options = _subprocess_options()
    if os.name == "nt":
        assert options["creationflags"] == subprocess.CREATE_NO_WINDOW
    else:
        assert "creationflags" not in options


class FakeResponse:
    status = 200

    async def all_headers(self):
        return {"content-type": "text/html; charset=utf-8"}


class FakeLocator:
    async def inner_text(self, timeout):
        return "Search evidence"


class FakePage:
    url = "https://example.com/final"

    async def route(self, _pattern, _handler):
        return None

    async def goto(self, _url, **_kwargs):
        return FakeResponse()

    async def content(self):
        return "<html><body>Search evidence</body></html>"

    def locator(self, _selector):
        return FakeLocator()


class FakeContext:
    pages = [FakePage()]


class FakeChromium:
    def __init__(self) -> None:
        self.options = None

    async def launch_persistent_context(self, **options):
        self.options = options
        return ClosableFakeContext()


class ClosableFakeContext(FakeContext):
    async def close(self):
        return None


class FakePlaywright:
    def __init__(self) -> None:
        self.chromium = FakeChromium()


@pytest.mark.asyncio
async def test_patchright_fetcher_returns_normalized_document(tmp_path, monkeypatch) -> None:
    fetcher = PatchrightFetcher(channel="chrome", headless=True)

    @asynccontextmanager
    async def fake_context(_request, profile, _proxy):
        assert profile == tmp_path / "profile" / "patchright"
        yield FakeContext()

    monkeypatch.setattr(fetcher, "_context", fake_context)
    document = await fetcher.fetch(
        FetchRequest(
            url="https://example.com",
            mode=FetchMode.CHROME_MANAGED,
            chrome_user_data_dir=str(tmp_path / "profile"),
        )
    )

    assert document.status_code == 200
    assert document.markdown == "Search evidence"
    assert document.metadata["engine"] == "patchright_chrome"


@pytest.mark.asyncio
async def test_camoufox_reports_missing_isolated_runtime(tmp_path) -> None:
    fetcher = CamoufoxFetcher(tmp_path / "missing-python.exe")
    with pytest.raises(StealthBrowserUnavailable, match="runtime is missing"):
        await fetcher.fetch(
            FetchRequest(
                url="https://example.com",
                mode=FetchMode.CHROME_MANAGED,
                chrome_user_data_dir=str(tmp_path / "profile"),
            )
        )


@pytest.mark.asyncio
async def test_patchright_can_bypass_rotating_system_proxy(tmp_path, monkeypatch) -> None:
    fetcher = PatchrightFetcher(channel="chrome", headless=True)
    playwright = FakePlaywright()

    class FakeManager:
        async def __aenter__(self):
            return playwright

        async def __aexit__(self, *_args):
            return None

    class FakePatchrightModule:
        @staticmethod
        def async_playwright():
            return FakeManager()

    monkeypatch.setitem(
        __import__("sys").modules,
        "patchright.async_api",
        FakePatchrightModule(),
    )
    request = FetchRequest(
        url="https://scholar.google.com",
        mode=FetchMode.CHROME_MANAGED,
        chrome_user_data_dir=str(tmp_path / "profile"),
        bypass_system_proxy=True,
    )

    async with fetcher._context(request, tmp_path / "profile", None):
        pass

    assert playwright.chromium.options["args"] == [
        "--disable-gpu",
        "--no-proxy-server",
        "--proxy-bypass-list=*",
        "--disable-quic",
    ]
    await fetcher.aclose()


@pytest.mark.asyncio
async def test_patchright_does_not_disable_proxy_when_explicit_proxy_is_configured(
    tmp_path,
) -> None:
    fetcher = PatchrightFetcher(channel="chrome", headless=True)
    request = FetchRequest(
        url="https://duckduckgo.com/?q=test",
        mode=FetchMode.CHROME_MANAGED,
        chrome_user_data_dir=str(tmp_path / "profile"),
        bypass_system_proxy=True,
        proxy_secret_ref="omnisearch://sticky-proxy",
    )

    options = fetcher._launch_options(
        request,
        tmp_path / "profile" / "patchright",
        {"server": "http://127.0.0.1:17897"},
    )

    assert options["proxy"] == {"server": "http://127.0.0.1:17897"}
    assert options["args"] == ["--disable-gpu", "--disable-quic"]


def test_patchright_can_enable_gpu_when_disable_gpu_is_false(tmp_path) -> None:
    fetcher = PatchrightFetcher(channel="chrome", headless=True, disable_gpu=False)
    request = FetchRequest(
        url="https://example.com",
        mode=FetchMode.CHROME_MANAGED,
        chrome_user_data_dir=str(tmp_path / "profile"),
    )

    options = fetcher._launch_options(
        request,
        tmp_path / "profile" / "patchright",
        None,
    )

    assert "args" not in options


@pytest.mark.asyncio
async def test_patchright_pools_and_reuses_warm_context_across_fetches(
    tmp_path, monkeypatch
) -> None:
    launches = 0
    closes = 0
    pages_created = 0
    pages_closed = 0

    class PooledPage(FakePage):
        async def close(self):
            nonlocal pages_closed
            pages_closed += 1

    class PooledContext:
        pages: list[FakePage] = []

        async def new_page(self):
            nonlocal pages_created
            pages_created += 1
            return PooledPage()

        async def close(self):
            nonlocal closes
            closes += 1

    class CountingChromium:
        async def launch_persistent_context(self, **_options):
            nonlocal launches
            launches += 1
            return PooledContext()

    class CountingPlaywright:
        chromium = CountingChromium()

    class FakeManager:
        async def __aenter__(self):
            return CountingPlaywright()

        async def __aexit__(self, *_args):
            return None

    class FakePatchrightModule:
        @staticmethod
        def async_playwright():
            return FakeManager()

    monkeypatch.setitem(
        __import__("sys").modules,
        "patchright.async_api",
        FakePatchrightModule(),
    )
    fetcher = PatchrightFetcher(channel="chrome", headless=True)
    request = FetchRequest(
        url="https://example.com",
        mode=FetchMode.CHROME_MANAGED,
        chrome_user_data_dir=str(tmp_path / "profile"),
    )

    first = await fetcher.fetch(request)
    second = await fetcher.fetch(request)

    assert first.status_code == 200
    assert second.status_code == 200
    assert launches == 1
    assert pages_created == 2
    assert pages_closed == 2
    assert closes == 0

    await fetcher.aclose()
    assert closes == 1


@pytest.mark.asyncio
async def test_patchright_active_idle_reaper_closes_context_without_new_requests(
    tmp_path, monkeypatch
) -> None:
    launches = 0
    closes = 0

    class PooledPage(FakePage):
        async def close(self):
            return None

    class PooledContext:
        pages: list[FakePage] = []

        async def new_page(self):
            return PooledPage()

        async def close(self):
            nonlocal closes
            closes += 1

    class CountingChromium:
        async def launch_persistent_context(self, **_options):
            nonlocal launches
            launches += 1
            return PooledContext()

    class CountingPlaywright:
        chromium = CountingChromium()

    class FakeManager:
        async def __aenter__(self):
            return CountingPlaywright()

        async def __aexit__(self, *_args):
            return None

    class FakePatchrightModule:
        @staticmethod
        def async_playwright():
            return FakeManager()

    monkeypatch.setitem(
        __import__("sys").modules,
        "patchright.async_api",
        FakePatchrightModule(),
    )
    fetcher = PatchrightFetcher(channel="chrome", headless=True, pool_idle_seconds=0.05)
    request = FetchRequest(
        url="https://example.com",
        mode=FetchMode.CHROME_MANAGED,
        chrome_user_data_dir=str(tmp_path / "profile"),
    )

    await fetcher.fetch(request)
    assert launches == 1
    assert closes == 0

    await asyncio.sleep(0.2)
    assert closes == 1

    await fetcher.aclose()


@pytest.mark.asyncio
async def test_camoufox_closes_transport_after_exit_and_timeout(tmp_path, monkeypatch) -> None:
    python_exe = tmp_path / "python.exe"
    python_exe.touch()
    transports = []

    class FakeTransport:
        def __init__(self) -> None:
            self.closed = 0

        def close(self) -> None:
            self.closed += 1

    class FakeProcess:
        def __init__(self, *, hang: bool) -> None:
            self.hang = hang
            self.returncode = None if hang else 0
            self.killed = False
            self._transport = FakeTransport()
            transports.append(self._transport)

        async def communicate(self, _stdin):
            if self.hang:
                await asyncio.sleep(1.0)
            payload = (
                'OMNISEARCH_CAMOUFOX_RESULT:{"final_url":"https://example.com",'
                '"status_code":200,"text":"ok"}'
            )
            return payload.encode("utf-8"), b""

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

        async def wait(self) -> int:
            return int(self.returncode or 0)

    hang_mode = False

    async def fake_exec(*_args, **_kwargs):
        return FakeProcess(hang=hang_mode)

    monkeypatch.setattr("omnisearch.fetchers.camoufox.asyncio.create_subprocess_exec", fake_exec)
    fetcher = CamoufoxFetcher(python_exe)
    req = FetchRequest(
        url="https://example.com",
        mode=FetchMode.CHROME_MANAGED,
        chrome_user_data_dir=str(tmp_path / "profile"),
        timeout_ms=1_000,
    )
    doc = await fetcher.fetch(req)
    assert doc.status_code == 200 and transports[0].closed == 1

    hang_mode = True
    orig_wait_for = asyncio.wait_for
    monkeypatch.setattr(
        "omnisearch.fetchers.camoufox.asyncio.wait_for",
        lambda coro, **_kw: orig_wait_for(coro, timeout=0.05),
    )
    with pytest.raises(StealthBrowserUnavailable, match="timed out"):
        await fetcher.fetch(req)
    assert transports[1].closed == 1


@pytest.mark.asyncio
async def test_patchright_bloat_flags_and_blocked_domains_routing(tmp_path) -> None:
    fetcher = PatchrightFetcher(disable_background_downloads=True)
    assert fetcher.pool_max_contexts == 4
    req = FetchRequest(
        url="https://www.google.com/search?q=test",
        mode=FetchMode.CHROME_MANAGED,
        chrome_user_data_dir=str(tmp_path / "profile"),
        block_ads=False,
        disable_resources=False,
        blocked_domains=("apis.google.com", "doubleclick.net"),
    )
    opts = fetcher._launch_options(req, tmp_path / "profile" / "patchright", None)
    assert all(flag in opts["args"] for flag in BLOAT_PREVENTION_CHROMIUM_FLAGS)

    events: list[tuple[str, str]] = []

    class FakeRoute:
        def __init__(self, url: str) -> None:
            self.request = type("Req", (), {"url": url, "resource_type": "script"})()

        async def abort(self) -> None:
            events.append(("abort", self.request.url))

        async def continue_(self) -> None:
            events.append(("continue", self.request.url))

    handler = fetcher._route_handler(req)
    await handler(FakeRoute("https://apis.google.com/js/api.js"))
    await handler(FakeRoute("https://pixel.doubleclick.net/collect"))
    await handler(FakeRoute("https://www.google.com/search?q=test"))
    assert events == [
        ("abort", "https://apis.google.com/js/api.js"),
        ("abort", "https://pixel.doubleclick.net/collect"),
        ("continue", "https://www.google.com/search?q=test"),
    ]
