import json
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest

from omnisearch.fetchers.ego import EgoBrowserFetcher, EgoBrowserUnavailable
from omnisearch.security import UnsafeUrlError
from omnisearch.services.interact import (
    PageAction,
    PageInteractionService,
    PageInteractRequest,
)
from omnisearch.storage.database import Database
from omnisearch.storage.documents import DocumentRepository


def _setup_interact_db(tmp_path: Path) -> tuple[Database, DocumentRepository]:
    database = Database(f"sqlite:///{(tmp_path / 'interact.db').as_posix()}")
    database.create_schema()
    return database, DocumentRepository(database)


def _file_uri_to_path(uri: str) -> Path:
    parsed = urlsplit(uri)
    if parsed.scheme != "file":
        raise ValueError(f"Expected file URI, got {uri!r}")
    raw_path = f"//{parsed.netloc}{parsed.path}" if parsed.netloc else parsed.path
    return Path(url2pathname(raw_path))


@pytest.mark.asyncio
async def test_ego_interact_keeps_session_and_closes_cleanly(
    tmp_path: Path, monkeypatch
) -> None:
    async def allow(_url: str) -> None:
        return None

    monkeypatch.setattr("omnisearch.services.interact.validate_public_url", allow)
    database, docs = _setup_interact_db(tmp_path)
    calls: list[str] = []

    async def runner(args):
        script_uri = args[3].removeprefix("await import(").rstrip(")")
        script_path = _file_uri_to_path(json.loads(script_uri))
        calls.append(script_path.read_text(encoding="utf-8"))
        marker = EgoBrowserFetcher._result_marker
        payload = {
            "taskSpaceId": 88,
            "finalUrl": "https://example.com/search?q=audio",
            "title": "Search Results",
            "contentType": "text/html",
            "html": (
                "<html><body><main><h1>Search Results</h1>"
                "<p>Detailed matched results for audio watermarking.</p></main></body></html>"
            ),
            "text": "Search Results\nDetailed matched results for audio watermarking.",
            "actionOutputs": [
                {"index": 0, "type": "fill", "status": "ok"},
                {"index": 1, "type": "click", "status": "ok"},
            ],
        }
        return 0, "", marker + json.dumps(payload)

    ego = EgoBrowserFetcher(tmp_path / "ego-scripts", runner=runner)
    service = PageInteractionService(ego, docs, tmp_path / "profiles")
    try:
        first = await service.interact(
            PageInteractRequest(
                url="https://example.com",
                actions=[
                    PageAction(type="fill", selector="input[name=q]", value="audio"),
                    PageAction(type="click", selector="button[type=submit]"),
                ],
                keep_session=True,
            )
        )
        assert first.backend == "ego"
        assert first.ego_task_space_id == 88
        assert first.actions_executed == 2
        assert first.stored is not None
        assert first.handoff_required is False
        assert "task.finish" not in calls[0]

        second = await service.interact(
            PageInteractRequest(
                session_id=first.session_id,
                actions=[PageAction(type="scroll", delta_y=400)],
                close_session=True,
            )
        )
        assert second.session_id == first.session_id
        assert "const SPACE_ID = 88;" in calls[1]
        assert "await task.finish({ keep: [] });" in calls[1]
        assert await service.close(first.session_id) is False
    finally:
        await service.aclose()
        database.engine.dispose()


@pytest.mark.asyncio
async def test_auto_falls_back_to_patchright_and_respects_handoff_rules(
    tmp_path: Path, monkeypatch
) -> None:
    async def check_url(url: str) -> None:
        if (urlsplit(url).hostname or "") == "127.0.0.1":
            raise UnsafeUrlError("private address")

    monkeypatch.setattr("omnisearch.services.interact.validate_public_url", check_url)
    database, docs = _setup_interact_db(tmp_path)

    async def broken_ego(_args):
        return 1, "", "ego-browser offline"

    async def fake_patchright(**kwargs):
        return {
            "finalUrl": kwargs["url"] or "https://example.com/portal",
            "title": "Verify you are human",
            "contentType": "text/html",
            "html": "<html><body><p>Please verify you are human (cf-turnstile).</p></body></html>",
            "text": "Please verify you are human",
            "actionOutputs": [{"index": 0, "type": "wait_ms", "status": "ok"}],
        }

    ego = EgoBrowserFetcher(tmp_path / "ego-scripts", runner=broken_ego)
    service = PageInteractionService(
        ego,
        docs,
        tmp_path / "profiles",
        patchright_runner=fake_patchright,
    )
    try:
        with pytest.raises(UnsafeUrlError):
            await service.interact(PageInteractRequest(url="http://127.0.0.1:8000"))

        with pytest.raises(EgoBrowserUnavailable):
            await service.interact(
                PageInteractRequest(
                    url="https://example.com/login",
                    handoff_to_user=True,
                )
            )

        res = await service.interact(
            PageInteractRequest(
                url="https://example.com/portal",
                actions=[PageAction(type="wait_ms", timeout_ms=200)],
                keep_session=False,
            )
        )
        assert res.backend == "patchright"
        assert res.handoff_required is True
        assert await service.close(res.session_id) is True

        with pytest.raises(LookupError, match="interact session not found"):
            await service.interact(PageInteractRequest(session_id="missing-id"))
    finally:
        await service.aclose()
        database.engine.dispose()


def test_action_validation_rejects_incomplete_actions() -> None:
    with pytest.raises(ValueError, match="requires selector"):
        PageAction(type="click")
    with pytest.raises(ValueError, match="requires selector and value"):
        PageAction(type="fill", selector="#q")
    with pytest.raises(ValueError, match="requires key value"):
        PageAction(type="press")


def test_session_id_rejects_path_traversal() -> None:
    from pydantic import ValidationError

    from omnisearch.services.interact_backends import resolve_interact_profile_dir

    for bad_id in ("../../../dir", "D:/foo/bar", "a/b", "a..b", "CON", "nul", "sess\n1"):
        with pytest.raises(ValidationError):
            PageInteractRequest(url="https://example.com", session_id=bad_id)
        with pytest.raises(ValueError):
            resolve_interact_profile_dir(Path("/tmp/profiles"), bad_id)


@pytest.mark.asyncio
async def test_patchright_session_route_ssrf_eviction_handoff_and_cleanup(
    tmp_path: Path, monkeypatch
) -> None:
    import sys
    from types import ModuleType

    from omnisearch.services import interact as interact_mod

    async def check_url(url: str) -> None:
        host = (urlsplit(url).hostname or "").lower()
        if host in {"127.0.0.1", "169.254.169.254"}:
            raise UnsafeUrlError(f"private address: {host}")

    monkeypatch.setattr("omnisearch.services.interact.validate_public_url", check_url)
    database, docs = _setup_interact_db(tmp_path)

    class _FakeRequest:
        def __init__(self, url: str, *, is_nav: bool = True, resource_type: str = "document"):
            self.url = url
            self._is_nav = is_nav
            self.resource_type = resource_type

        def is_navigation_request(self) -> bool:
            return self._is_nav

    class _FakeRoute:
        def __init__(self, req: _FakeRequest) -> None:
            self.request = req
            self.aborted = False
            self.continued = False

        async def abort(self, _reason: str = "") -> None:
            self.aborted = True

        async def continue_(self) -> None:
            self.continued = True

    created_contexts: list[object] = []
    manager_exits = 0
    fail_launch = False
    html_body = "<html><body><p>Normal page body content.</p></body></html>"
    redirect_to: str | None = None

    class _FakePage:
        def __init__(self) -> None:
            self.url = "about:blank"
            self.handler = None
            self.closed = False

        async def route(self, _pattern: str, handler) -> None:
            self.handler = handler

        async def goto(self, url: str, **_kwargs) -> None:
            nav_route = _FakeRoute(_FakeRequest(url, is_nav=True))
            await self.handler(nav_route)
            if nav_route.aborted:
                raise RuntimeError("net::ERR_BLOCKED_BY_CLIENT")
            self.url = url
            sub_route = _FakeRoute(
                _FakeRequest(
                    "http://169.254.169.254/latest/meta-data/",
                    is_nav=False,
                    resource_type="xhr",
                )
            )
            await self.handler(sub_route)
            assert sub_route.aborted is True

        async def click(self, _sel: str, **_kwargs) -> None:
            if redirect_to:
                r = _FakeRoute(_FakeRequest(redirect_to, is_nav=True))
                await self.handler(r)
                if r.aborted:
                    raise RuntimeError("net::ERR_BLOCKED_BY_CLIENT")
                self.url = redirect_to

        async def evaluate(self, script: str, *_args):
            if "finalUrl" in script:
                return {
                    "finalUrl": self.url,
                    "title": "Portal",
                    "contentType": "text/html",
                    "html": html_body,
                    "text": "Waiting",
                }
            return None

    class _FakeContext:
        def __init__(self, profile: str) -> None:
            self.profile = profile
            self.pages = [_FakePage()]
            self.closed = False
            created_contexts.append(self)

        async def new_page(self):
            return self.pages[0]

        async def close(self) -> None:
            self.closed = True

    class _FakeChromium:
        async def launch_persistent_context(self, profile: str, **_kwargs):
            if fail_launch:
                raise RuntimeError("browser crashed on launch")
            return _FakeContext(profile)

    class _FakePlaywright:
        def __init__(self) -> None:
            self.chromium = _FakeChromium()

    class _FakeManager:
        async def __aenter__(self):
            return _FakePlaywright()

        async def __aexit__(self, *_args):
            nonlocal manager_exits
            manager_exits += 1

    fake_patchright_pkg = ModuleType("patchright")
    fake_async_api = ModuleType("patchright.async_api")
    fake_async_api.async_playwright = lambda: _FakeManager()
    fake_patchright_pkg.async_api = fake_async_api
    monkeypatch.setitem(sys.modules, "patchright", fake_patchright_pkg)
    monkeypatch.setitem(sys.modules, "patchright.async_api", fake_async_api)

    async def offline_ego(_args):
        return 1, "", "ego offline"

    ego = EgoBrowserFetcher(tmp_path / "ego-scripts", runner=offline_ego)
    service = PageInteractionService(
        ego,
        docs,
        tmp_path / "profiles",
        max_sessions=1,
    )
    try:
        # 1. max_sessions=1 must NOT self-evict first session and tracks active profile dir
        res1 = await service.interact(
            PageInteractRequest(
                url="https://example.com/start",
                session_id="sess-1",
                keep_session=True,
            )
        )
        assert res1.session_id == "sess-1"
        assert created_contexts[-1].closed is False
        assert service.active_profile_dirs() == {
            (tmp_path / "profiles" / "interact" / "sess-1").resolve()
        }

        # 2. Creating a second session evicts sess-1 cleanly before launch
        res2 = await service.interact(
            PageInteractRequest(
                url="https://example.com/second",
                session_id="sess-2",
                keep_session=True,
            )
        )
        assert res2.session_id == "sess-2"
        assert created_contexts[0].closed is True
        assert created_contexts[1].closed is False

        # 3. Click redirect SSRF raises UnsafeUrlError and closes context without leaking
        redirect_to = "http://127.0.0.1:8000/internal"
        with pytest.raises(UnsafeUrlError):
            await service.interact(
                PageInteractRequest(
                    url="https://example.com/safe",
                    session_id="sess-ssrf",
                    actions=[PageAction(type="click", selector="a.bad")],
                    keep_session=True,
                )
            )
        redirect_to = None
        assert created_contexts[-1].closed is True
        assert "sess-ssrf" not in service._sessions

        # 4. keep_session=False with HTML-only turnstile keeps session alive for handoff
        html_body = (
            "<html><head><title>Portal</title></head>"
            '<body><div class="cf-turnstile"></div></body></html>'
        )
        handoff_res = await service.interact(
            PageInteractRequest(
                url="https://example.com/challenge",
                session_id="sess-handoff",
                keep_session=False,
            )
        )
        assert handoff_res.handoff_required is True
        assert created_contexts[-1].closed is False
        assert await service.close("sess-handoff") is True
        assert created_contexts[-1].closed is True

        # 5. Launch failure cleans up manager.__aexit__
        fail_launch = True
        before_exits = manager_exits
        with pytest.raises(RuntimeError, match="crashed"):
            await interact_mod.run_patchright_session(
                session_id="sess-fail",
                existing=None,
                chrome_profile_root=tmp_path / "profiles",
                headless=True,
                patchright_channel="chrome",
                url="https://example.com",
                actions=[],
                timeout_ms=5_000,
                url_validator=check_url,
            )
        assert manager_exits == before_exits + 1
    finally:
        await service.aclose()
        database.engine.dispose()


@pytest.mark.asyncio
async def test_ego_run_process_enforces_timeout_and_challenge_finish_guard(
    tmp_path: Path,
) -> None:
    import sys

    ego = EgoBrowserFetcher(tmp_path / "ego-scripts")
    script = ego._render_interact_script(
        url="https://example.com",
        actions=[],
        ego_task_space_id=None,
        task_name="t",
        timeout_ms=5_000,
        keep_session=False,
        close_session=False,
        challenge_markers=("cf-turnstile",),
    )
    assert "if (!keepForHandoff) { await task.finish({ keep: [] }); }" in script
    assert "assertPublicPageUrl" in script

    with pytest.raises(EgoBrowserUnavailable, match="timed out"):
        await ego._run_process(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            timeout_seconds=0.1,
        )


@pytest.mark.asyncio
async def test_context_route_redirect_hop_and_ego_ipv6_ula_blocking(
    tmp_path: Path, monkeypatch
) -> None:
    import shutil
    import subprocess
    import sys
    from types import ModuleType

    from omnisearch.fetchers.ego import _JS_PUBLIC_URL_HELPERS
    from omnisearch.services.interact_backends import run_patchright_session

    assert "/^(fe[89ab]|f[cd]|ff|::ffff:)/" in _JS_PUBLIC_URL_HELPERS
    if node_bin := shutil.which("node"):
        js_probe = (
            f"{_JS_PUBLIC_URL_HELPERS}\n"
            "for (const u of ['http://[fc00::1]/', 'http://[fd12::1]/', "
            "'http://[ff02::1]/', 'http://localhost./', 'http://svc.internal./']) {\n"
            "  let blocked = false;\n"
            "  try { assertPublicPageUrl(u); } catch { blocked = true; }\n"
            "  if (!blocked) throw new Error('Expected block: ' + u);\n"
            "}\n"
            "assertPublicPageUrl('https://example.com/ok');\n"
        )
        proc = subprocess.run([node_bin, "-e", js_probe], check=False, capture_output=True)
        assert proc.returncode == 0, proc.stderr.decode()

    async def check_url(url: str) -> None:
        if (urlsplit(url).hostname or "").lower() == "127.0.0.1":
            raise UnsafeUrlError("private address: 127.0.0.1")

    class _FakeReq:
        def __init__(self, url: str) -> None:
            self.url = url
            self.resource_type = "document"

        def is_navigation_request(self) -> bool:
            return True

    class _FakePage:
        def __init__(self, ctx) -> None:
            self.url = "about:blank"
            self._ctx = ctx

        async def goto(self, url: str, **_kwargs) -> None:
            for cb in self._ctx.listeners:
                cb(_FakeReq(url))
                cb(_FakeReq("http://127.0.0.1:8000/internal-hop"))
                cb(_FakeReq("https://example.com/final"))
            self.url = "https://example.com/final"

    class _FakeCtx:
        def __init__(self) -> None:
            self.pages = [_FakePage(self)]
            self.listeners = []
            self.closed = False
            self.route_registered = False

        async def route(self, _pat: str, _handler) -> None:
            self.route_registered = True

        def on(self, event: str, cb) -> None:
            if event == "request":
                self.listeners.append(cb)

        async def close(self) -> None:
            self.closed = True

    ctx = _FakeCtx()

    class _FakeChromium:
        async def launch_persistent_context(self, *_args, **_kwargs):
            return ctx

    class _FakePlaywright:
        chromium = _FakeChromium()

    class _FakeManager:
        async def __aenter__(self):
            return _FakePlaywright()

        async def __aexit__(self, *_args):
            return None

    fake_pkg = ModuleType("patchright")
    fake_api = ModuleType("patchright.async_api")
    fake_api.async_playwright = lambda: _FakeManager()
    fake_pkg.async_api = fake_api
    monkeypatch.setitem(sys.modules, "patchright", fake_pkg)
    monkeypatch.setitem(sys.modules, "patchright.async_api", fake_api)

    with pytest.raises(UnsafeUrlError, match="127.0.0.1"):
        await run_patchright_session(
            session_id="sess-hop",
            existing=None,
            chrome_profile_root=tmp_path / "profiles",
            headless=True,
            patchright_channel="chrome",
            url="https://example.com/start",
            actions=[],
            timeout_ms=5_000,
            url_validator=check_url,
        )
    assert ctx.route_registered is True
    assert ctx.closed is True


@pytest.mark.asyncio
async def test_resumed_session_precheck_and_post_backend_store_failure_cleanup(
    tmp_path: Path, monkeypatch
) -> None:
    import sys
    from types import ModuleType

    async def check_url(url: str) -> None:
        if (urlsplit(url).hostname or "").lower() == "127.0.0.1":
            raise UnsafeUrlError("private address: 127.0.0.1")

    monkeypatch.setattr("omnisearch.services.interact.validate_public_url", check_url)
    database, docs = _setup_interact_db(tmp_path)

    actions_called: list[str] = []
    created_contexts: list[object] = []

    class _FakePage:
        def __init__(self) -> None:
            self.url = "about:blank"

        async def route(self, _pat: str, _handler) -> None:
            return None

        async def goto(self, url: str, **_kwargs) -> None:
            self.url = url

        async def click(self, sel: str, **_kwargs) -> None:
            actions_called.append(sel)

        async def evaluate(self, script: str, *_args):
            if "finalUrl" in script:
                return {
                    "finalUrl": self.url,
                    "title": "Portal",
                    "contentType": "text/html",
                    "html": "<html><body><p>Body text</p></body></html>",
                    "text": "Body text",
                }
            return None

    class _FakeCtx:
        def __init__(self) -> None:
            self.pages = [_FakePage()]
            self.closed = False
            created_contexts.append(self)

        async def new_page(self):
            return self.pages[0]

        async def close(self) -> None:
            self.closed = True

    class _FakeChromium:
        async def launch_persistent_context(self, *_args, **_kwargs):
            return _FakeCtx()

    class _FakePlaywright:
        chromium = _FakeChromium()

    class _FakeManager:
        async def __aenter__(self):
            return _FakePlaywright()

        async def __aexit__(self, *_args):
            return None

    fake_pkg = ModuleType("patchright")
    fake_api = ModuleType("patchright.async_api")
    fake_api.async_playwright = lambda: _FakeManager()
    fake_pkg.async_api = fake_api
    monkeypatch.setitem(sys.modules, "patchright", fake_pkg)
    monkeypatch.setitem(sys.modules, "patchright.async_api", fake_api)

    async def offline_ego(_args):
        return 1, "", "ego offline"

    ego = EgoBrowserFetcher(tmp_path / "ego-scripts", runner=offline_ego)
    resumed_script = ego._render_interact_script(
        url=None,
        actions=[{"type": "click", "selector": "#next"}],
        ego_task_space_id=10,
        task_name="t",
        timeout_ms=5_000,
        keep_session=True,
        close_session=False,
    )
    assert "observedNavUrls" in resumed_script
    assert "routeTarget" in resumed_script
    assert "} else {\n    await assertSafeState();\n  }" in resumed_script

    service = PageInteractionService(ego, docs, tmp_path / "profiles")
    try:
        res = await service.interact(
            PageInteractRequest(
                url="https://example.com/start",
                session_id="sess-drift",
                keep_session=True,
            )
        )
        assert res.session_id == "sess-drift"
        # Simulate user/idle drift onto a loopback page before resumed action 0
        service._sessions["sess-drift"].page.url = "http://127.0.0.1:8000/admin"
        with pytest.raises(UnsafeUrlError, match="127.0.0.1"):
            await service.interact(
                PageInteractRequest(
                    session_id="sess-drift",
                    actions=[PageAction(type="click", selector="#secret")],
                )
            )
        assert actions_called == []
        assert created_contexts[0].closed is True
        assert "sess-drift" not in service._sessions

        # Post-backend documents.store failure must still close newly created context
        monkeypatch.setattr(
            docs,
            "store",
            lambda _doc: (_ for _ in ()).throw(RuntimeError("disk full")),
        )
        with pytest.raises(RuntimeError, match="disk full"):
            await service.interact(
                PageInteractRequest(
                    url="https://example.com/ok",
                    session_id="sess-store-fail",
                    keep_session=True,
                )
            )
        assert created_contexts[-1].closed is True
        assert "sess-store-fail" not in service._sessions
    finally:
        await service.aclose()
        database.engine.dispose()


def test_file_uri_to_path_preserves_posix_root_and_decodes_local_uri(
    tmp_path: Path, monkeypatch
) -> None:
    from urllib.parse import unquote

    local_script = tmp_path / "script with spaces.mjs"
    local_script.write_text("export default 1;", encoding="utf-8")
    assert _file_uri_to_path(local_script.as_uri()) == local_script.resolve()

    seen_raw_paths: list[str] = []

    def posix_url2pathname(path: str) -> str:
        seen_raw_paths.append(path)
        return unquote(path)

    monkeypatch.setitem(globals(), "url2pathname", posix_url2pathname)
    posix_uri = "file:///tmp/pytest-of-runner/pytest-0/ego-scripts/interact%201.mjs"
    parsed = _file_uri_to_path(posix_uri)
    assert seen_raw_paths == ["/tmp/pytest-of-runner/pytest-0/ego-scripts/interact%201.mjs"]
    assert parsed.as_posix().endswith("/tmp/pytest-of-runner/pytest-0/ego-scripts/interact 1.mjs")

    with pytest.raises(ValueError, match="Expected file URI"):
        _file_uri_to_path("https://example.com/script.mjs")
