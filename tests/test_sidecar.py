from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from omnisearch import __version__
from omnisearch.apps.sidecar import (
    SIDECAR_PROXY_SECRET_REF,
    SIDECAR_TOKEN_HEADER,
    create_sidecar_app,
    resolve_sidecar_config,
    run,
)
from omnisearch.config import Settings
from omnisearch.fetchers.models import FetchedDocument, FetchRequest
from omnisearch.fetchers.scrapling import ScraplingFetcher
from omnisearch.fetchers.stealth import PatchrightFetcher
from omnisearch.security import UnsafeUrlError
from omnisearch.services.interact_backends import InteractSession


async def _allow_all_urls(_url: str) -> None:
    return None


async def _block_private_urls(url: str) -> None:
    host = (urlsplit(url).hostname or "").lower()
    if host in {"127.0.0.1", "localhost", "169.254.169.254"}:
        raise UnsafeUrlError(f"non-public host blocked: {host}")


class FakeFetcher:
    def __init__(
        self,
        backend_name: str,
        *,
        raw_bytes: bytes | None = None,
        final_url: str | None = None,
    ) -> None:
        self.backend_name = backend_name
        self._secret_resolver: Any = None
        self.calls: list[dict[str, Any]] = []
        self.closed = False
        self.raw_bytes = raw_bytes
        self.final_url = final_url

    def pool_stats(self) -> dict[str, Any]:
        return {"backend": self.backend_name, "active_contexts": 0, "closed": self.closed}

    async def fetch(self, request: FetchRequest) -> FetchedDocument:
        resolved_proxy = None
        if request.proxy_secret_ref is not None:
            resolved_proxy = await asyncio.to_thread(
                self._secret_resolver, request.proxy_secret_ref
            )
        self.calls.append({"request": request, "resolved_proxy": resolved_proxy})
        return FetchedDocument(
            url=request.url,
            final_url=self.final_url or request.url,
            mode=request.mode,
            status_code=200,
            content_type="application/octet-stream" if self.raw_bytes is not None else "text/html",
            markdown=f"fetched by {self.backend_name}",
            raw_html=f"<html><body>{self.backend_name}</body></html>",
            raw_bytes=self.raw_bytes,
            metadata={"engine": self.backend_name},
        )

    async def aclose(self) -> None:
        self.closed = True


class FakeClosableContext:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def _make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    return Settings(
        _env_file=None,
        runtime_dir=tmp_path / "runtime",
        chrome_user_data_dir=tmp_path / "profiles",
        camoufox_enabled=False,
        **overrides,
    )


def test_auth_required_and_health_contract(tmp_path: Path) -> None:
    patchright = FakeFetcher("patchright_chrome")
    scrapling = FakeFetcher("scrapling_chrome")
    camoufox = FakeFetcher("camoufox")
    app = create_sidecar_app(
        settings=_make_settings(tmp_path),
        token="secret-token",
        idle_shutdown_seconds=0,
        patchright_fetcher=patchright,
        scrapling_fetcher=scrapling,
        camoufox_fetcher=camoufox,
        url_validator=_allow_all_urls,
    )

    with TestClient(app) as client:
        assert client.get("/v1/ready").status_code == 401
        assert client.get("/v1/ready", headers={SIDECAR_TOKEN_HEADER: "secret-token"}).is_success
        health = client.get("/health")
        assert health.status_code == 200
        body = health.json()
        assert body["status"] == "ok"
        assert body["version"] == __version__
        assert body["backends"] == ["patchright_chrome", "scrapling_chrome", "camoufox"]
        assert body["pool_stats"]["patchright"]["backend"] == "patchright_chrome"
        assert body["pool_stats"]["scrapling"]["backend"] == "scrapling_chrome"
        assert body["active_interact_sessions"] == 0
        assert isinstance(body["idle_seconds"], float)

        for headers in ({}, {SIDECAR_TOKEN_HEADER: "wrong-token"}):
            fetch_resp = client.post(
                "/v1/fetch",
                headers=headers,
                json={"backend": "patchright_chrome", "url": "https://example.com"},
            )
            assert fetch_resp.status_code == 401
            assert fetch_resp.json()["error_code"] == "UNAUTHORIZED"

            interact_resp = client.post(
                "/v1/interact",
                headers=headers,
                json={"url": "https://example.com"},
            )
            assert interact_resp.status_code == 401
            assert interact_resp.json()["error_code"] == "UNAUTHORIZED"

            delete_resp = client.delete("/v1/interact/sess-1", headers=headers)
            assert delete_resp.status_code == 401
            assert delete_resp.json()["error_code"] == "UNAUTHORIZED"

        assert patchright.calls == []
        assert scrapling.calls == []
        assert camoufox.calls == []

    assert patchright.closed is True
    assert scrapling.closed is True
    assert camoufox.closed is True


def test_non_loopback_host_without_token_is_rejected(tmp_path: Path) -> None:
    assert resolve_sidecar_config(host="127.0.0.1", token=None, env={}).host == "127.0.0.1"
    assert resolve_sidecar_config(host="::1", token=None, env={}).host == "::1"
    assert resolve_sidecar_config(host="localhost", token=None, env={}).host == "localhost"
    assert (
        resolve_sidecar_config(host="0.0.0.0", token="tok", env={}).token == "tok"
    )

    for host in ("0.0.0.0", "192.168.1.10", "::"):
        with pytest.raises(ValueError, match="OMNISEARCH_SIDECAR_TOKEN"):
            resolve_sidecar_config(host=host, token=None, env={})

    with pytest.raises(ValueError, match="OMNISEARCH_SIDECAR_TOKEN"):
        create_sidecar_app(
            settings=_make_settings(tmp_path),
            host="0.0.0.0",
            token="",
            patchright_fetcher=FakeFetcher("patchright_chrome"),
            scrapling_fetcher=FakeFetcher("scrapling_chrome"),
            camoufox_fetcher=None,
        )

    with pytest.raises(ValueError, match="OMNISEARCH_SIDECAR_TOKEN"):
        run(["--host", "0.0.0.0", "--token", ""])


def test_fetch_dispatches_backends_proxy_and_binary_serialization(tmp_path: Path) -> None:
    binary_payload = b"\x89PNG\r\n\x1a\n\xff\x00\xfe"
    patchright = FakeFetcher("patchright_chrome", raw_bytes=binary_payload)
    scrapling = FakeFetcher("scrapling_chrome")
    camoufox = FakeFetcher("camoufox")
    app = create_sidecar_app(
        settings=_make_settings(tmp_path),
        token="secret-token",
        idle_shutdown_seconds=0,
        patchright_fetcher=patchright,
        scrapling_fetcher=scrapling,
        camoufox_fetcher=camoufox,
        url_validator=_allow_all_urls,
    )
    headers = {SIDECAR_TOKEN_HEADER: "secret-token"}

    with TestClient(app) as client:
        resp_p = client.post(
            "/v1/fetch",
            headers=headers,
            json={
                "backend": "patchright_chrome",
                "url": "https://example.com/a",
                "proxy_url": "http://127.0.0.1:17997",
                "wait_after_load_ms": 150,
            },
        )
        assert resp_p.status_code == 200
        body_p = resp_p.json()
        assert body_p["markdown"] == "fetched by patchright_chrome"
        assert body_p["raw_bytes"] is None
        assert body_p["raw_bytes_b64"] == base64.b64encode(binary_payload).decode("ascii")
        assert patchright.calls[0]["request"].proxy_secret_ref == SIDECAR_PROXY_SECRET_REF
        assert patchright.calls[0]["resolved_proxy"] == {"server": "http://127.0.0.1:17997"}

        resp_p2 = client.post(
            "/v1/fetch",
            headers=headers,
            json={"backend": "patchright_chrome", "url": "https://example.com/no-proxy"},
        )
        assert resp_p2.status_code == 200
        assert patchright.calls[1]["request"].proxy_secret_ref is None
        assert patchright.calls[1]["resolved_proxy"] is None

        resp_s = client.post(
            "/v1/fetch",
            headers=headers,
            json={
                "backend": "scrapling_chrome",
                "url": "https://example.com/b",
                "proxy_url": "socks5://user:pass@127.0.0.1:17998",
                "solve_cloudflare": True,
            },
        )
        assert resp_s.status_code == 200
        assert resp_s.json()["raw_bytes_b64"] is None
        assert scrapling.calls[0]["request"].proxy_secret_ref == SIDECAR_PROXY_SECRET_REF
        assert scrapling.calls[0]["resolved_proxy"] == {
            "server": "socks5://127.0.0.1:17998",
            "username": "user",
            "password": "pass",
        }
        assert scrapling.calls[0]["request"].solve_cloudflare is True

        resp_c = client.post(
            "/v1/fetch",
            headers=headers,
            json={
                "backend": "camoufox",
                "url": "https://example.com/c",
                "proxy_url": "https://127.0.0.1:17999",
            },
        )
        assert resp_c.status_code == 200
        assert camoufox.calls[0]["request"].proxy_secret_ref == SIDECAR_PROXY_SECRET_REF
        assert camoufox.calls[0]["resolved_proxy"] == {"server": "https://127.0.0.1:17999"}

        bad_proxy = client.post(
            "/v1/fetch",
            headers=headers,
            json={
                "backend": "patchright_chrome",
                "url": "https://example.com/d",
                "proxy_url": "ftp://127.0.0.1:21",
            },
        )
        assert bad_proxy.status_code == 422
        assert bad_proxy.json()["error_code"] == "VALIDATION_ERROR"


def test_camoufox_unavailable_and_ssrf_blocked(tmp_path: Path) -> None:
    patchright = FakeFetcher("patchright_chrome")
    scrapling = FakeFetcher("scrapling_chrome")
    app = create_sidecar_app(
        settings=_make_settings(tmp_path),
        token="secret-token",
        idle_shutdown_seconds=0,
        patchright_fetcher=patchright,
        scrapling_fetcher=scrapling,
        camoufox_fetcher=None,
        url_validator=_block_private_urls,
    )
    headers = {SIDECAR_TOKEN_HEADER: "secret-token"}

    with TestClient(app) as client:
        assert client.get("/health").json()["backends"] == [
            "patchright_chrome",
            "scrapling_chrome",
        ]

        unavailable = client.post(
            "/v1/fetch",
            headers=headers,
            json={"backend": "camoufox", "url": "https://example.com"},
        )
        assert unavailable.status_code == 503
        assert unavailable.json()["error_code"] == "BACKEND_UNAVAILABLE"

        ssrf = client.post(
            "/v1/fetch",
            headers=headers,
            json={"backend": "patchright_chrome", "url": "http://127.0.0.1:8000/secret"},
        )
        assert ssrf.status_code == 422
        assert ssrf.json()["error_code"] == "UNSAFE_URL"
        assert patchright.calls == []
        assert scrapling.calls == []


def test_interact_lifecycle_reserved_name_and_delete(tmp_path: Path) -> None:
    created_contexts: list[FakeClosableContext] = []

    async def fake_runner(**kwargs: Any):
        existing: InteractSession | None = kwargs["existing"]
        if existing is None:
            ctx = FakeClosableContext()
            created_contexts.append(ctx)
            session = InteractSession(
                session_id=kwargs["session_id"],
                backend="patchright",
                last_url=kwargs["url"] or "",
                context=ctx,
            )
        else:
            session = existing
        url = kwargs["url"] or session.last_url
        return (
            {
                "finalUrl": url,
                "title": "Portal",
                "contentType": "text/html",
                "html": "<html><body><p>ok</p></body></html>",
                "text": "ok",
                "actionOutputs": [
                    {"index": idx, "type": action["type"], "status": "ok"}
                    for idx, action in enumerate(kwargs["actions"])
                ],
            },
            session,
        )

    patchright = FakeFetcher("patchright_chrome")
    scrapling = FakeFetcher("scrapling_chrome")
    app = create_sidecar_app(
        settings=_make_settings(tmp_path),
        token="secret-token",
        idle_shutdown_seconds=0,
        patchright_fetcher=patchright,
        scrapling_fetcher=scrapling,
        camoufox_fetcher=None,
        url_validator=_block_private_urls,
        patchright_runner=fake_runner,
    )
    headers = {SIDECAR_TOKEN_HEADER: "secret-token"}

    with TestClient(app) as client:
        reserved = client.post(
            "/v1/interact",
            headers=headers,
            json={"url": "https://example.com", "session_id": "CON"},
        )
        assert reserved.status_code == 422
        assert reserved.json()["error_code"] == "VALIDATION_ERROR"

        reserved_lower = client.post(
            "/v1/interact",
            headers=headers,
            json={"url": "https://example.com", "session_id": "nul"},
        )
        assert reserved_lower.status_code == 422

        created = client.post(
            "/v1/interact",
            headers=headers,
            json={
                "url": "https://example.com/start",
                "session_id": "sess-1",
                "actions": [{"type": "wait_ms", "timeout_ms": 200}],
                "keep_session": True,
            },
        )
        assert created.status_code == 200
        data = created.json()
        assert data["session_id"] == "sess-1"
        assert data["backend"] == "patchright"
        assert data["final_url"] == "https://example.com/start"
        assert data["title"] == "Portal"
        assert data["content_type"] == "text/html"
        assert data["action_outputs"] == [{"index": 0, "type": "wait_ms", "status": "ok"}]
        assert client.get("/health").json()["active_interact_sessions"] == 1

        resumed = client.post(
            "/v1/interact",
            headers=headers,
            json={
                "session_id": "sess-1",
                "actions": [{"type": "scroll", "delta_y": 300}],
                "keep_session": True,
                "close_session": False,
            },
        )
        assert resumed.status_code == 200
        assert resumed.json()["final_url"] == "https://example.com/start"
        assert len(created_contexts) == 1
        assert created_contexts[0].closed is False

        closed_via_post = client.post(
            "/v1/interact",
            headers=headers,
            json={"session_id": "sess-1", "close_session": True},
        )
        assert closed_via_post.status_code == 200
        assert created_contexts[0].closed is True
        assert client.get("/health").json()["active_interact_sessions"] == 0

        created2 = client.post(
            "/v1/interact",
            headers=headers,
            json={
                "url": "https://example.com/two",
                "session_id": "sess-2",
                "keep_session": True,
            },
        )
        assert created2.status_code == 200
        assert created_contexts[1].closed is False

        deleted = client.delete("/v1/interact/sess-2", headers=headers)
        assert deleted.status_code == 200
        assert deleted.json() == {"session_id": "sess-2", "closed": True}
        assert created_contexts[1].closed is True

        deleted_again = client.delete("/v1/interact/sess-2", headers=headers)
        assert deleted_again.status_code == 200
        assert deleted_again.json() == {"session_id": "sess-2", "closed": False}

        created3 = client.post(
            "/v1/interact",
            headers=headers,
            json={
                "url": "https://example.com/three",
                "session_id": "sess-3",
                "keep_session": True,
            },
        )
        assert created3.status_code == 200
        assert created_contexts[2].closed is False

    assert created_contexts[2].closed is True
    assert patchright.closed is True
    assert scrapling.closed is True


@pytest.mark.asyncio
async def test_idle_auto_shutdown_respects_active_sessions_and_triggers_callback(
    tmp_path: Path,
) -> None:
    now = 100.0
    callback_calls = 0

    class FakeServer:
        should_exit = False

    def fake_clock() -> float:
        return now

    async def on_idle() -> None:
        nonlocal callback_calls
        callback_calls += 1

    patchright = FakeFetcher("patchright_chrome")
    scrapling = FakeFetcher("scrapling_chrome")
    server = FakeServer()
    app = create_sidecar_app(
        settings=_make_settings(tmp_path),
        token="secret-token",
        idle_shutdown_seconds=10.0,
        idle_check_interval_seconds=0.05,
        patchright_fetcher=patchright,
        scrapling_fetcher=scrapling,
        camoufox_fetcher=None,
        clock=fake_clock,
        on_idle_shutdown=on_idle,
        uvicorn_server=server,
    )
    state = app.state.sidecar

    ctx = FakeClosableContext()
    state.interact_sessions["live"] = InteractSession(
        session_id="live",
        backend="patchright",
        last_url="https://example.com",
        context=ctx,
    )
    now = 120.0
    assert await state.check_idle_once() is False
    assert server.should_exit is False
    assert patchright.closed is False

    state.interact_sessions.clear()
    state.in_flight_requests = 1
    assert await state.check_idle_once() is False
    assert server.should_exit is False

    state.in_flight_requests = 0
    assert await state.check_idle_once() is True
    assert state.idle_triggered is True
    assert server.should_exit is True
    assert callback_calls == 1
    assert patchright.closed is True
    assert scrapling.closed is True
    assert await state.check_idle_once() is False
    assert callback_calls == 1


def test_default_fetchers_preserve_gpu_and_download_redlines(tmp_path: Path) -> None:
    app = create_sidecar_app(
        settings=_make_settings(tmp_path),
        token="secret-token",
        idle_shutdown_seconds=0,
    )
    state = app.state.sidecar
    assert isinstance(state.patchright, PatchrightFetcher)
    assert isinstance(state.scrapling, ScraplingFetcher)
    assert state.patchright.disable_gpu is True
    assert state.patchright.disable_background_downloads is True
    assert state.scrapling.disable_gpu is True
    assert state.scrapling.disable_background_downloads is True
    assert state.camoufox is None
