import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest

from omnisearch.fetchers import ego as ego_mod
from omnisearch.security import UnsafeUrlError
from omnisearch.services import interact as interact_mod
from omnisearch.services import interact_backends as ib_mod
from omnisearch.services.interact import PageAction, PageInteractionService, PageInteractRequest
from omnisearch.storage.database import Database
from omnisearch.storage.documents import DocumentRepository


def _setup_interact_db(tmp_path: Path) -> tuple[Database, DocumentRepository]:
    database = Database(f"sqlite:///{(tmp_path / 'interact.db').as_posix()}")
    database.create_schema()
    return database, DocumentRepository(database)


async def _allow(_url: str) -> None:
    return None


async def _offline_ego(_args):
    return 1, "", "ego offline"


async def _ret(val):
    return val


async def _check_private_url(url: str) -> None:
    host = (urlsplit(url).hostname or "").lower()
    if host in {"127.0.0.1", "169.254.169.254"}:
        raise UnsafeUrlError(f"private address: {host}")


def _boom_store(_doc):
    raise RuntimeError("disk full")


def _install_fake_patchright(monkeypatch, *, make_context, on_exit=None) -> None:
    class _FakeChromium:
        async def launch_persistent_context(self, profile: str, **kwargs):
            return await make_context(profile, kwargs)

    class _FakePlaywright:
        chromium = _FakeChromium()

    class _FakeManager:
        async def __aenter__(self):
            return _FakePlaywright()

        async def __aexit__(self, *_a):
            if on_exit:
                on_exit()

    pkg, api = ModuleType("patchright"), ModuleType("patchright.async_api")
    api.async_playwright = _FakeManager
    pkg.async_api = api
    monkeypatch.setitem(sys.modules, "patchright", pkg)
    monkeypatch.setitem(sys.modules, "patchright.async_api", api)


def _req(url: str | None = None, sid: str | None = None, **kw) -> PageInteractRequest:
    return PageInteractRequest(url=url, session_id=sid, **kw)


class _FakeReq:
    def __init__(self, url: str, *, is_nav: bool = True, rtype: str = "document"):
        self.url, self._is_nav, self.resource_type = url, is_nav, rtype

    def is_navigation_request(self) -> bool:
        return self._is_nav


class _FakeRoute:
    def __init__(self, req: _FakeReq) -> None:
        self.request, self.aborted, self.continued = req, False, False

    async def abort(self, _reason: str = "") -> None:
        self.aborted = True

    async def continue_(self) -> None:
        self.continued = True


class _FakePage:
    def __init__(self, redirect=None, body=None, on_click=None, sub=False):
        self.url, self.handler = "about:blank", None
        self._redirect, self._body, self._on_click, self._sub = redirect, body, on_click, sub

    async def route(self, _pat: str, handler) -> None:
        self.handler = handler

    async def goto(self, url: str, **_kw) -> None:
        nav = _FakeRoute(_FakeReq(url, is_nav=True))
        await self.handler(nav)
        if nav.aborted:
            raise RuntimeError("net::ERR_BLOCKED_BY_CLIENT")
        self.url = url
        if self._sub:
            sub = _FakeRoute(
                _FakeReq("http://169.254.169.254/latest/meta-data/", is_nav=False, rtype="xhr")
            )
            await self.handler(sub)
            assert sub.aborted is True

    async def click(self, sel: str, **_kw) -> None:
        if self._on_click:
            self._on_click(sel)
        if target := (self._redirect() if self._redirect else None):
            r = _FakeRoute(_FakeReq(target, is_nav=True))
            await self.handler(r)
            if r.aborted:
                raise RuntimeError("net::ERR_BLOCKED_BY_CLIENT")
            self.url = target

    async def evaluate(self, script: str, *_args):
        if "finalUrl" not in script:
            return None
        html = (
            self._body()
            if callable(self._body)
            else (self._body or "<html><body><p>Body</p></body></html>")
        )
        return {"finalUrl": self.url, "title": "Portal", "contentType": "text/html",
                "html": html, "text": "Waiting"}


class _FakeCtx:
    def __init__(self, profile: str = "", **page_kw) -> None:
        self.profile, self.closed, self.pages = profile, False, [_FakePage(**page_kw)]

    async def new_page(self):
        return self.pages[0]

    async def close(self) -> None:
        self.closed = True


class _HopPage:
    def __init__(self, ctx) -> None:
        self.url, self._ctx = "about:blank", ctx

    async def goto(self, url: str, **_kw) -> None:
        for cb in self._ctx.listeners:
            cb(_FakeReq(url))
            cb(_FakeReq("http://127.0.0.1:8000/internal-hop"))
            cb(_FakeReq("https://example.com/final"))
        self.url = "https://example.com/final"


class _HopCtx(_FakeCtx):
    def __init__(self) -> None:
        self.listeners, self.closed, self.route_registered = [], False, False
        self.pages = [_HopPage(self)]

    async def route(self, _pat: str, _handler) -> None:
        self.route_registered = True

    def on(self, event: str, cb) -> None:
        if event == "request":
            self.listeners.append(cb)


def _make_ego(tmp_path: Path, runner=_offline_ego) -> ego_mod.EgoBrowserFetcher:
    return ego_mod.EgoBrowserFetcher(tmp_path / "ego-scripts", runner=runner)


@pytest.mark.asyncio
async def test_ego_interact_keeps_session_and_closes_cleanly(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("omnisearch.services.interact.validate_public_url", _allow)
    database, docs = _setup_interact_db(tmp_path)
    calls: list[str] = []

    async def runner(args):
        raw_uri = json.loads(args[3].removeprefix("await import(").rstrip(")"))
        calls.append(Path(url2pathname(urlsplit(raw_uri).path)).read_text(encoding="utf-8"))
        payload = {
            "taskSpaceId": 88, "finalUrl": "https://example.com/search?q=audio",
            "title": "Search Results", "contentType": "text/html",
            "html": "<html><body><main><h1>Search</h1><p>Matched.</p></main></body></html>",
            "text": "Search\nMatched.",
            "actionOutputs": [{"index": 0, "type": "fill", "status": "ok"},
                              {"index": 1, "type": "click", "status": "ok"}],
        }
        return 0, "", ego_mod.EgoBrowserFetcher._result_marker + json.dumps(payload)

    service = PageInteractionService(_make_ego(tmp_path, runner), docs, tmp_path / "profiles")
    try:
        first = await service.interact(_req(
            "https://example.com",
            actions=[
                PageAction(type="fill", selector="input[name=q]", value="audio"),
                PageAction(type="click", selector="button[type=submit]"),
            ],
            keep_session=True,
        ))
        assert first.backend == "ego" and first.ego_task_space_id == 88
        assert first.actions_executed == 2 and first.stored is not None
        assert first.handoff_required is False and "task.finish" not in calls[0]
        second = await service.interact(_req(
            sid=first.session_id,
            actions=[PageAction(type="scroll", delta_y=400)], close_session=True,
        ))
        assert second.session_id == first.session_id and "const SPACE_ID = 88;" in calls[1]
        assert "await task.finish({ keep: [] });" in calls[1]
        assert await service.close(first.session_id) is False
    finally:
        await service.aclose()
        database.engine.dispose()


@pytest.mark.asyncio
async def test_auto_falls_back_to_patchright_and_respects_handoff_rules(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr("omnisearch.services.interact.validate_public_url", _check_private_url)
    database, docs = _setup_interact_db(tmp_path)

    async def fake_patchright(**kwargs):
        return {
            "finalUrl": kwargs["url"] or "https://example.com/portal",
            "title": "Verify you are human", "contentType": "text/html",
            "html": "<html><body><p>Verify you are human (cf-turnstile).</p></body></html>",
            "text": "Verify you are human",
            "actionOutputs": [{"index": 0, "type": "wait_ms", "status": "ok"}],
        }

    service = PageInteractionService(
        _make_ego(tmp_path), docs, tmp_path / "profiles", patchright_runner=fake_patchright
    )
    try:
        with pytest.raises(UnsafeUrlError):
            await service.interact(_req("http://127.0.0.1:8000"))
        with pytest.raises(ego_mod.EgoBrowserUnavailable):
            await service.interact(_req("https://example.com/login", handoff_to_user=True))
        res = await service.interact(_req(
            "https://example.com/portal",
            actions=[PageAction(type="wait_ms", timeout_ms=200)], keep_session=False,
        ))
        assert res.backend == "patchright" and res.handoff_required is True
        assert await service.close(res.session_id) is True
        with pytest.raises(LookupError, match="interact session not found"):
            await service.interact(_req(sid="missing-id"))
    finally:
        await service.aclose()
        database.engine.dispose()


def test_action_validation_and_aliases() -> None:
    for act, msg in (
        ({"type": "click"}, "requires selector"),
        ({"type": "fill", "selector": "#q"}, "requires selector and value"),
        ({"type": "press"}, "requires key value"),
    ):
        with pytest.raises(ValueError, match=msg):
            PageAction(**act)
    wait_ms = PageAction.model_validate({"type": "wait", "ms": 250})
    assert wait_ms.type == "wait_ms" and wait_ms.timeout_ms == 250
    sleep_dur = PageAction.model_validate({"type": "sleep", "duration_ms": 500})
    assert sleep_dur.type == "wait_ms" and sleep_dur.timeout_ms == 500
    wait_val = PageAction.model_validate({"type": "wait", "value": "750"})
    assert wait_val.type == "wait_ms" and wait_val.timeout_ms == 750 and wait_val.value is None
    wait_sel = PageAction.model_validate({"type": "wait_selector", "value": "#ready"})
    assert wait_sel.selector == "#ready" and wait_sel.value is None


def test_session_id_rejects_path_traversal() -> None:
    from pydantic import ValidationError

    for bad_id in ("../../../dir", "D:/foo/bar", "a/b", "a..b", "CON", "nul", "sess\n1"):
        with pytest.raises(ValidationError):
            _req("https://example.com", bad_id)
        with pytest.raises(ValueError):
            ib_mod.resolve_interact_profile_dir(Path("/tmp/profiles"), bad_id)


@pytest.mark.asyncio
async def test_patchright_session_route_ssrf_eviction_handoff_and_cleanup(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr("omnisearch.services.interact.validate_public_url", _check_private_url)
    database, docs = _setup_interact_db(tmp_path)
    created_contexts, launched_args, manager_exits, fail_launch = [], [], 0, False
    html_body, redirect_to = "<html><body><p>Normal body.</p></body></html>", None

    async def make_ctx(profile: str, kwargs: dict):
        if fail_launch:
            raise RuntimeError("browser crashed on launch")
        launched_args.append(kwargs.get("args"))
        ctx = _FakeCtx(profile, redirect=lambda: redirect_to, body=lambda: html_body, sub=True)
        created_contexts.append(ctx)
        return ctx

    def count_exit() -> None:
        nonlocal manager_exits
        manager_exits += 1

    _install_fake_patchright(monkeypatch, make_context=make_ctx, on_exit=count_exit)
    service = PageInteractionService(
        _make_ego(tmp_path), docs, tmp_path / "profiles", max_sessions=1
    )
    try:
        res1 = await service.interact(_req("https://example.com/1", "sess-1", keep_session=True))
        expected_dir = (tmp_path / "profiles" / "interact" / "sess-1").resolve()
        assert res1.session_id == "sess-1" and created_contexts[-1].closed is False
        assert service.active_profile_dirs() == {expected_dir}
        assert "--disable-component-update" in launched_args[-1]
        assert "--disk-cache-size=33554432" in launched_args[-1]
        res2 = await service.interact(_req("https://example.com/2", "sess-2", keep_session=True))
        assert res2.session_id == "sess-2" and created_contexts[0].closed is True
        assert not expected_dir.exists() and created_contexts[1].closed is False

        redirect_to = "http://127.0.0.1:8000/internal"
        with pytest.raises(UnsafeUrlError):
            await service.interact(_req(
                "https://example.com/safe", "sess-ssrf",
                actions=[PageAction(type="click", selector="a.bad")], keep_session=True,
            ))
        redirect_to = None
        assert created_contexts[-1].closed is True and "sess-ssrf" not in service._sessions

        html_body = "<html><body><div class='cf-turnstile'></div></body></html>"
        handoff_res = await service.interact(
            _req("https://example.com/c", "s-h", keep_session=False)
        )
        assert handoff_res.handoff_required is True and created_contexts[-1].closed is False
        assert await service.close("s-h") is True and created_contexts[-1].closed is True

        fail_launch = True
        before_exits = manager_exits
        with pytest.raises(RuntimeError, match="crashed"):
            await interact_mod.run_patchright_session(
                session_id="s-fail", existing=None, chrome_profile_root=tmp_path / "profiles",
                headless=True, patchright_channel="chrome", url="https://example.com",
                actions=[], timeout_ms=5_000, url_validator=_check_private_url,
            )
        assert manager_exits == before_exits + 1
    finally:
        await service.aclose()
        database.engine.dispose()


@pytest.mark.asyncio
async def test_ego_run_process_enforces_timeout_and_challenge_finish_guard(tmp_path: Path) -> None:
    ego = _make_ego(tmp_path)
    script = ego._render_interact_script(
        url="https://example.com", actions=[], ego_task_space_id=None, task_name="t",
        timeout_ms=5_000, keep_session=False, close_session=False,
        challenge_markers=("cf-turnstile",),
    )
    assert "if (!keepForHandoff) { await task.finish({ keep: [] }); }" in script
    assert "assertPublicPageUrl" in script
    with pytest.raises(ego_mod.EgoBrowserUnavailable, match="timed out"):
        await ego._run_process(
            [sys.executable, "-c", "import time; time.sleep(5)"], timeout_seconds=0.1
        )


@pytest.mark.asyncio
async def test_context_route_redirect_hop_and_ego_ipv6_ula_blocking(
    tmp_path: Path, monkeypatch
) -> None:
    assert "/^(fe[89ab]|f[cd]|ff|::ffff:)/" in ego_mod._JS_PUBLIC_URL_HELPERS
    if node_bin := shutil.which("node"):
        js_probe = (
            f"{ego_mod._JS_PUBLIC_URL_HELPERS}\n"
            "for (const u of ['http://[fc00::1]/', 'http://[fd12::1]/', "
            "'http://[ff02::1]/', 'http://localhost./', 'http://svc.internal./']) {\n"
            "  let blocked = false; try { assertPublicPageUrl(u); } catch { blocked = true; }\n"
            "  if (!blocked) throw new Error('Expected block: ' + u);\n}\n"
            "assertPublicPageUrl('https://example.com/ok');\n"
        )
        proc = subprocess.run([node_bin, "-e", js_probe], check=False, capture_output=True)
        assert proc.returncode == 0, proc.stderr.decode()
    ctx = _HopCtx()
    _install_fake_patchright(monkeypatch, make_context=lambda _p, _k: _ret(ctx))
    with pytest.raises(UnsafeUrlError, match="127.0.0.1"):
        await ib_mod.run_patchright_session(
            session_id="sess-hop", existing=None, chrome_profile_root=tmp_path / "profiles",
            headless=True, patchright_channel="chrome", url="https://example.com/start",
            actions=[], timeout_ms=5_000, url_validator=_check_private_url,
        )
    assert ctx.route_registered is True and ctx.closed is True


@pytest.mark.asyncio
async def test_resumed_session_precheck_store_failure_and_profile_cleanup(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr("omnisearch.services.interact.validate_public_url", _check_private_url)
    database, docs = _setup_interact_db(tmp_path)
    actions_called, created_contexts = [], []

    def make_resumed_ctx(_p, _k):
        ctx = _FakeCtx(on_click=actions_called.append)
        created_contexts.append(ctx)
        return _ret(ctx)

    _install_fake_patchright(monkeypatch, make_context=make_resumed_ctx)
    ego = _make_ego(tmp_path)
    script = ego._render_interact_script(
        url=None, actions=[{"type": "click", "selector": "#next"}], ego_task_space_id=10,
        task_name="t", timeout_ms=5_000, keep_session=True, close_session=False,
    )
    assert "observedNavUrls" in script and "routeTarget" in script
    assert "} else {\n    await assertSafeState();\n  }" in script
    service = PageInteractionService(ego, docs, tmp_path / "profiles")
    try:
        res = await service.interact(_req("https://example.com/s", "s-drift", keep_session=True))
        assert res.session_id == "s-drift"
        service._sessions["s-drift"].page.url = "http://127.0.0.1:8000/admin"
        with pytest.raises(UnsafeUrlError, match="127.0.0.1"):
            await service.interact(
                _req(sid="s-drift", actions=[PageAction(type="click", selector="#secret")])
            )
        assert actions_called == [] and created_contexts[0].closed is True
        assert "s-drift" not in service._sessions
        monkeypatch.setattr(docs, "store", _boom_store)
        with pytest.raises(RuntimeError, match="disk full"):
            await service.interact(_req("https://example.com/ok", "s-fail", keep_session=True))
        assert created_contexts[-1].closed is True and "s-fail" not in service._sessions
        victim = tmp_path / "victim-profile"
        victim.mkdir()
        await ib_mod.close_interact_entry(
            ib_mod.InteractSession(
                session_id="v", backend="patchright", last_url="", profile_dir=victim
            ),
            ego,
        )
        assert not victim.exists()
    finally:
        await service.aclose()
        database.engine.dispose()


@pytest.mark.asyncio
async def test_prefer_ego_auto_false_uses_patchright_unless_handoff_or_explicit_ego(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr("omnisearch.services.interact.validate_public_url", _allow)
    database, docs = _setup_interact_db(tmp_path)

    async def forbidden_ego(_args):
        raise AssertionError("ego must not run for backend=auto when prefer_ego_auto=False")

    async def fake_patchright(**kwargs):
        return {
            "finalUrl": kwargs["url"],
            "title": "Headless",
            "contentType": "text/html",
            "html": "<html><body><p>Headless body content</p></body></html>",
            "text": "Headless body content",
            "actionOutputs": [],
        }

    service = PageInteractionService(
        _make_ego(tmp_path, runner=forbidden_ego),
        docs,
        tmp_path / "profiles",
        prefer_ego_auto=False,
        patchright_runner=fake_patchright,
    )
    try:
        auto_res = await service.interact(_req("https://example.com/auto", keep_session=False))
        assert auto_res.backend == "patchright"
        with pytest.raises(AssertionError, match="ego must not run"):
            await service.interact(
                PageInteractRequest(
                    url="https://example.com/handoff",
                    handoff_to_user=True,
                    keep_session=False,
                )
            )
        with pytest.raises(AssertionError, match="ego must not run"):
            await service.interact(
                PageInteractRequest(
                    url="https://example.com/explicit-ego",
                    backend="ego",
                    keep_session=False,
                )
            )
    finally:
        await service.aclose()
        database.engine.dispose()
