import asyncio
from dataclasses import dataclass

import pytest
from pydantic import ValidationError

from omnisearch.fetchers import FetchMode, FetchPolicyError, FetchRequest, ScraplingFetcher
from omnisearch.fetchers.scrapling_options import BLOAT_PREVENTION_CHROMIUM_FLAGS


@dataclass
class FakeResponse:
    url: str = "https://example.com/final"
    status: int = 200
    headers: dict | None = None
    html_content: str = "<html><body><article>Evidence</article></body></html>"

    def markdown(self, *, css_selector=None, main_content_only=False) -> str:
        assert css_selector is None
        assert main_content_only is True
        return "Evidence"


@pytest.mark.asyncio
async def test_http_fetch_normalizes_document() -> None:
    calls = []

    async def fake_get(url: str, **kwargs):
        calls.append((url, kwargs))
        return FakeResponse(headers={"content-type": "text/html"})

    fetcher = ScraplingFetcher(http_fetch=fake_get)
    document = await fetcher.fetch(FetchRequest(url="https://example.com"))
    assert document.markdown == "Evidence"
    assert str(document.final_url) == "https://example.com/final"
    assert document.metadata["engine"] == "scrapling"
    assert calls[0][1] == {
        "timeout": 30_000,
        "proxy": None,
        "impersonate": "chrome",
        "retries": 3,
        "retry_delay": 1,
        "follow_redirects": "safe",
    }


@pytest.mark.asyncio
async def test_managed_chrome_preserves_full_scrapling_capabilities(tmp_path) -> None:
    captured = {}

    async def fake_chrome(url: str, **kwargs):
        captured.update(kwargs)
        return FakeResponse(headers={})

    fetcher = ScraplingFetcher(chrome_fetch=fake_chrome)
    await fetcher.fetch(
        FetchRequest(
            url="https://example.com/app",
            mode=FetchMode.CHROME_MANAGED,
            chrome_user_data_dir=str(tmp_path / "dedicated-profile"),
            solve_cloudflare=True,
            hide_canvas=True,
            pierce_shadow=True,
            record_requests=True,
            max_recorded_requests=50,
        )
    )
    assert captured["real_chrome"] is True
    assert captured["solve_cloudflare"] is True
    assert captured["hide_canvas"] is True
    assert captured["pierce_shadow"] is True
    assert captured["record_requests"] is True
    assert captured["max_recorded_requests"] == 50
    assert captured["retries"] == 3


@pytest.mark.asyncio
async def test_managed_chrome_keeps_one_attempt_when_extra_retries_are_disabled(
    tmp_path,
) -> None:
    captured = {}

    async def fake_chrome(url: str, **kwargs):
        captured.update(kwargs)
        return FakeResponse(headers={})

    fetcher = ScraplingFetcher(chrome_fetch=fake_chrome)
    await fetcher.fetch(
        FetchRequest(
            url="https://example.com",
            mode=FetchMode.CHROME_MANAGED,
            chrome_user_data_dir=str(tmp_path / "profile"),
            retries=0,
        )
    )

    assert captured["retries"] == 1


@pytest.mark.asyncio
async def test_ego_mode_cannot_leak_into_scrapling() -> None:
    fetcher = ScraplingFetcher()
    with pytest.raises(FetchPolicyError, match="dedicated ego adapter"):
        await fetcher.fetch(
            FetchRequest(url="https://example.com", mode=FetchMode.EGO_BROWSER)
        )


def test_cdp_requires_explicit_endpoint() -> None:
    with pytest.raises(ValidationError, match="explicit authorized endpoint"):
        FetchRequest(url="https://example.com", mode=FetchMode.CHROME_CDP)


@pytest.mark.asyncio
async def test_proxy_credentials_are_resolved_outside_task_payload(tmp_path) -> None:
    captured = {}

    async def fake_chrome(url: str, **kwargs):
        captured.update(kwargs)
        return FakeResponse(headers={})

    fetcher = ScraplingFetcher(
        chrome_fetch=fake_chrome,
        secret_resolver=lambda ref: {"server": "http://proxy.test", "username": ref},
    )
    await fetcher.fetch(
        FetchRequest(
            url="https://example.com",
            mode=FetchMode.CHROME_MANAGED,
            chrome_user_data_dir=str(tmp_path / "profile"),
            proxy_secret_ref="vault://proxy/research",
        )
    )
    assert captured["proxy"]["username"] == "vault://proxy/research"


@pytest.mark.asyncio
async def test_http_proxy_dictionary_is_normalized_for_curl_engine() -> None:
    captured = {}

    async def fake_get(url: str, **kwargs):
        captured.update(kwargs)
        return FakeResponse(headers={})

    fetcher = ScraplingFetcher(
        http_fetch=fake_get,
        secret_resolver=lambda _ref: {
            "server": "http://127.0.0.1:17897",
            "username": "agent",
            "password": "secret",
        },
    )
    await fetcher.fetch(
        FetchRequest(
            url="https://example.com",
            mode=FetchMode.HTTP,
            proxy_secret_ref="omnisearch://sticky-proxy",
        )
    )

    assert captured["proxy"] == "http://127.0.0.1:17897"
    assert captured["proxy_auth"] == ("agent", "secret")


@pytest.mark.asyncio
async def test_scrapling_pools_and_reuses_stealthy_session_across_fetches(tmp_path) -> None:
    started = 0
    closed = 0
    fetches: list[str] = []

    class FakeStealthySession:
        def __init__(self, **_kwargs) -> None:
            self.kwargs = _kwargs

        async def start(self) -> None:
            nonlocal started
            started += 1

        async def fetch(self, url: str, **_kwargs):
            fetches.append(url)
            return FakeResponse(url=url, headers={"content-type": "text/html"})

        async def close(self) -> None:
            nonlocal closed
            closed += 1

    fetcher = ScraplingFetcher(chrome_session_factory=FakeStealthySession)
    request = FetchRequest(
        url="https://example.com/search?q=test",
        mode=FetchMode.CHROME_MANAGED,
        chrome_user_data_dir=str(tmp_path / "profile"),
        retries=0,
    )

    first = await fetcher.fetch(request)
    second = await fetcher.fetch(request)

    assert first.status_code == 200
    assert second.status_code == 200
    assert started == 1
    assert len(fetches) == 2
    assert closed == 0

    await fetcher.aclose()
    assert closed == 1


@pytest.mark.asyncio
async def test_scrapling_sanitizes_unsafe_gpu_flags_and_sets_device_scale_factor(
    tmp_path,
) -> None:
    class FakeStealthySession:
        def __init__(self, **kwargs) -> None:
            self.kwargs = kwargs
            self._browser_options = {
                "args": [
                    "--disable-blink-features=AutomationControlled",
                    "--ignore-gpu-blocklist",
                    "--run-all-compositor-stages-before-draw",
                    "--disable-layer-tree-host-memory-pressure",
                    "--disable-partial-raster",
                    "--disable-checker-imaging",
                    "--enable-surface-synchronization",
                    "--disable-new-content-rendering-timeout",
                ]
            }
            self.args_at_start: list[str] = []
            captured.append(self)

        async def start(self) -> None:
            self.args_at_start = list(self._browser_options["args"])

        async def fetch(self, url: str, **_kwargs):
            return FakeResponse(url=url, headers={"content-type": "text/html"})

        async def close(self) -> None:
            return None

    captured: list[FakeStealthySession] = []

    fetcher = ScraplingFetcher(
        chrome_session_factory=FakeStealthySession,
        enable_session_pool=False,
    )
    await fetcher.fetch(
        FetchRequest(
            url="https://example.com",
            mode=FetchMode.CHROME_MANAGED,
            chrome_user_data_dir=str(tmp_path / "profile"),
            retries=0,
        )
    )

    assert len(captured) == 1
    session = captured[0]
    assert session.kwargs["additional_args"] == {"device_scale_factor": 1}
    assert session.args_at_start == [
        "--disable-blink-features=AutomationControlled",
        "--disable-gpu",
    ]


@pytest.mark.asyncio
async def test_scrapling_closes_pages_after_pooled_fetch_while_reusing_session(
    tmp_path,
) -> None:
    started = 0
    pages_closed = 0
    closed = 0

    class FakeStealthySession:
        def __init__(self, **_kwargs) -> None:
            pass

        async def start(self) -> None:
            nonlocal started
            started += 1

        async def fetch(self, url: str, **_kwargs):
            return FakeResponse(url=url, headers={"content-type": "text/html"})

        async def close_pages(self) -> None:
            nonlocal pages_closed
            pages_closed += 1

        async def close(self) -> None:
            nonlocal closed
            closed += 1

    fetcher = ScraplingFetcher(chrome_session_factory=FakeStealthySession)
    request = FetchRequest(
        url="https://example.com/search?q=test",
        mode=FetchMode.CHROME_MANAGED,
        chrome_user_data_dir=str(tmp_path / "profile"),
        retries=0,
    )

    await fetcher.fetch(request)
    await fetcher.fetch(request)

    assert started == 1
    assert pages_closed == 2
    assert closed == 0

    await fetcher.aclose()
    assert closed == 1


@pytest.mark.asyncio
async def test_scrapling_active_idle_reaper_closes_session_without_new_requests(
    tmp_path,
) -> None:
    started = 0
    closed = 0

    class FakeStealthySession:
        def __init__(self, **_kwargs) -> None:
            pass

        async def start(self) -> None:
            nonlocal started
            started += 1

        async def fetch(self, url: str, **_kwargs):
            return FakeResponse(url=url, headers={"content-type": "text/html"})

        async def close(self) -> None:
            nonlocal closed
            closed += 1

    fetcher = ScraplingFetcher(
        chrome_session_factory=FakeStealthySession,
        pool_idle_seconds=0.05,
    )
    request = FetchRequest(
        url="https://example.com/search?q=idle",
        mode=FetchMode.CHROME_MANAGED,
        chrome_user_data_dir=str(tmp_path / "profile"),
        retries=0,
    )

    await fetcher.fetch(request)
    assert started == 1
    assert closed == 0

    await asyncio.sleep(0.2)
    assert closed == 1

    await fetcher.aclose()


@pytest.mark.asyncio
async def test_scrapling_forwards_load_dom_and_blocked_domains_only_when_set(tmp_path) -> None:
    captured: list[dict] = []

    async def fake_chrome(url: str, **kwargs):
        return captured.append(kwargs) or FakeResponse(url=url, headers={})

    class PoolSession:
        def __init__(self, **_kwargs) -> None:
            pass

        async def start(self) -> None:
            pass

        async def fetch(self, url: str, **kwargs):
            return captured.append(kwargs) or FakeResponse(url=url, headers={})

        async def close(self) -> None:
            pass

    base = FetchRequest(
        url="https://example.com",
        mode=FetchMode.CHROME_MANAGED,
        chrome_user_data_dir=str(tmp_path / "profile"),
        retries=0,
    )
    custom = base.model_copy(update={"load_dom": False, "blocked_domains": ("apis.google.com",)})
    fetcher = ScraplingFetcher(chrome_fetch=fake_chrome)
    await fetcher.fetch(base)
    await fetcher.fetch(custom)
    pooled = ScraplingFetcher(chrome_session_factory=PoolSession)
    await pooled.fetch(custom)
    dom = {"apis.google.com"}
    assert "load_dom" not in captured[0] and "blocked_domains" not in captured[0]
    assert captured[1]["load_dom"] is False and captured[1]["blocked_domains"] == dom
    assert captured[2]["load_dom"] is False and captured[2]["blocked_domains"] == dom
    await pooled.aclose()


@pytest.mark.asyncio
async def test_scrapling_bloat_flags_opt_in_and_timeout_reuses_alive_session(tmp_path) -> None:
    state = {"started": 0, "closed": 0, "pages": 0, "fail": True}
    created: list = []

    class Session:
        def __init__(self, **_kwargs) -> None:
            self._browser_options: dict = {}
            self._is_alive = True
            created.append(self)

        async def start(self) -> None:
            state["started"] += 1

        async def fetch(self, url: str, **_kwargs):
            if state["fail"]:
                raise TimeoutError("timed out")
            return FakeResponse(url=url, headers={"content-type": "text/html"})

        async def close_pages(self) -> None:
            state["pages"] += 1

        async def close(self) -> None:
            state["closed"] += 1

    fetcher = ScraplingFetcher(chrome_session_factory=Session, disable_background_downloads=True)
    assert fetcher.pool_max_sessions == 4
    req = FetchRequest(
        url="https://example.com",
        mode=FetchMode.CHROME_MANAGED,
        chrome_user_data_dir=str(tmp_path / "profile"),
        retries=0,
    )
    with pytest.raises(TimeoutError):
        await fetcher.fetch(req)
    assert state["pages"] == 1 and state["closed"] == 0
    assert all(f in created[0]._browser_options["args"] for f in BLOAT_PREVENTION_CHROMIUM_FLAGS)
    state["fail"] = False
    assert (await fetcher.fetch(req)).status_code == 200
    assert state["started"] == 1 and state["closed"] == 0
    state["fail"] = True
    created[0]._is_alive = False
    with pytest.raises(TimeoutError):
        await fetcher.fetch(req)
    assert state["closed"] == 1
    await fetcher.aclose()


def test_google_video_embeds_are_scoped_to_lightweight_search(tmp_path) -> None:
    from omnisearch.fetchers.scrapling_options import (
        build_browser_options,
        build_session_fetch_kwargs,
        build_session_key,
    )

    def request(url: str, light: bool = True) -> FetchRequest:
        return FetchRequest(
            url=url,
            mode=FetchMode.CHROME_MANAGED,
            chrome_user_data_dir=str(tmp_path / "profile"),
            disable_resources=light,
            blocked_domains=("example.org",),
        )

    for host in ("www.google.com", "www.google.co.jp"):
        url = f"https://{host}/search?q=video"
        search = request(url)
        expected = {"example.org", "youtube.com", "youtube-nocookie.com"}
        assert build_browser_options(search, None)["blocked_domains"] == expected
        assert build_session_fetch_kwargs(search)["blocked_domains"] == expected
        assert build_session_key(search, None) == build_session_key(request(url, False), None)
    for other in (
        request(url, False),
        request("https://www.google.com/maps"),
        request("https://www.google.com.example.org/search"),
        request("https://www.youtube.com/search"),
    ):
        assert build_session_fetch_kwargs(other)["blocked_domains"] == {"example.org"}


@pytest.mark.asyncio
async def test_google_filter_does_not_lock_or_leak_into_reused_profile(tmp_path) -> None:
    sessions = []
    calls = []

    class Session:
        def __init__(self, **kwargs):
            sessions.append(kwargs)

        async def start(self):
            pass

        async def fetch(self, url, **kwargs):
            calls.append(kwargs)
            return FakeResponse(url=url)

        async def close(self):
            pass

    fetcher = ScraplingFetcher(chrome_session_factory=Session)
    try:
        for url in ("https://www.google.com/search?q=video", "https://www.youtube.com/"):
            await fetcher.fetch(FetchRequest(
                url=url, mode=FetchMode.CHROME_MANAGED, disable_resources=True,
                chrome_user_data_dir=str(tmp_path / "same-profile"),
            ))
        assert len(sessions) == 1
        assert "blocked_domains" not in sessions[0]
        assert "youtube.com" in calls[0]["blocked_domains"]
        assert "blocked_domains" not in calls[1]
    finally:
        await fetcher.aclose()
