from fastapi.testclient import TestClient

from omnisearch.apps.api.main import app


def test_api_research_lifecycle(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(
        "OMNISEARCH_DATABASE_URL", f"sqlite:///{(tmp_path / 'api.db').as_posix()}"
    )
    from omnisearch.config import get_settings

    get_settings.cache_clear()
    with TestClient(app) as client:
        created = client.post(
            "/v1/research",
            json={"question": "调查 AI 音频水印检测与定位", "original_language": "zh-CN"},
        )
        assert created.status_code == 201
        research_id = created.json()["id"]
        assert client.post(f"/v1/research/{research_id}/plan").status_code == 200
        assert client.post(f"/v1/research/{research_id}/start").status_code == 200
        completed = client.post(f"/v1/research/{research_id}/complete")
        assert completed.json()["status"] == "completed"
        events = client.get(f"/v1/research/{research_id}/events").json()
        assert len(events) == 4


def test_api_exposes_agent_search_pool(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(
        "OMNISEARCH_DATABASE_URL", f"sqlite:///{(tmp_path / 'sources.db').as_posix()}"
    )
    from omnisearch.config import get_settings

    get_settings.cache_clear()
    with TestClient(app) as client:
        response = client.get("/v1/sources", params={"category": "academic"})
        assert response.status_code == 200
        source_ids = {source["source_id"] for source in response.json()}
        assert {"arxiv", "crossref", "openalex"} <= source_ids

        google = client.get("/v1/sources/google")
        assert google.status_code == 200
        assert {item["backend"] for item in google.json()["adapters"]} == {
                "patchright_chrome+scrapling_chrome+ego_browser+camoufox",
            "ego_browser",
        }


def test_api_key_protects_non_health_routes(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(
        "OMNISEARCH_DATABASE_URL", f"sqlite:///{(tmp_path / 'auth.db').as_posix()}"
    )
    monkeypatch.setenv("OMNISEARCH_SERVICE_API_KEY", "test-secret")
    from omnisearch.config import get_settings

    get_settings.cache_clear()
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/v1/sources").status_code == 401
        response = client.get(
            "/v1/sources", headers={"Authorization": "Bearer test-secret"}
        )
        assert response.status_code == 200
    get_settings.cache_clear()


def test_api_diagnostics_alias_and_maintenance_endpoint(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(
        "OMNISEARCH_DATABASE_URL", f"sqlite:///{(tmp_path / 'diag.db').as_posix()}"
    )
    monkeypatch.setenv("OMNISEARCH_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("OMNISEARCH_OBJECT_STORE_PATH", str(tmp_path / "objects"))
    monkeypatch.setenv("OMNISEARCH_CHROME_USER_DATA_DIR", str(tmp_path / "chrome-profile"))
    from omnisearch.config import get_settings

    get_settings.cache_clear()
    with TestClient(app) as client:
        aliased = client.get("/v1/sources/google_browser")
        assert aliased.status_code == 200
        assert aliased.json()["source_id"] == "google"

        diagnostics = client.get("/v1/provider-diagnostics")
        assert diagnostics.status_code == 200
        runtime_info = diagnostics.json()["runtime"]
        assert "browser_pools" in runtime_info
        assert "sticky_proxy" in runtime_info
        assert "doh_cache" in runtime_info
        assert "chrome_profiles" in runtime_info

        maint = client.post("/v1/maintenance")
        assert maint.status_code == 200
        assert set(maint.json()) == {
            "orphan_drafts_removed",
            "provider_attempts_pruned",
            "chrome_profiles_removed",
            "runtime_logs_and_temp_cleaned",
            "sqlite_chunks_compacted",
            "orphan_objects_removed",
        }
    get_settings.cache_clear()


def test_api_map_site_endpoint(tmp_path, monkeypatch) -> None:
    from omnisearch.services.site_map import MappedUrl, SiteMapReport

    monkeypatch.setenv(
        "OMNISEARCH_DATABASE_URL", f"sqlite:///{(tmp_path / 'map_api.db').as_posix()}"
    )
    from omnisearch.config import get_settings

    get_settings.cache_clear()
    with TestClient(app) as client:
        async def fake_map(command):
            return SiteMapReport(
                seed_url=command.seed_url,
                urls=[
                    MappedUrl(
                        url="https://example.com/docs",
                        source="sitemap",
                        relevance_score=1.0,
                    )
                ],
                sitemaps_checked=["https://example.com/sitemap.xml"],
                total_discovered=1,
                skipped_by_robots=0,
                stopped_reason="exhausted",
            )

        monkeypatch.setattr(app.state.site_mapper, "map", fake_map)
        resp = client.post(
            "/v1/map-site",
            json={"seed_url": "https://example.com", "search": "docs"},
        )
        assert resp.status_code == 200
        assert resp.json()["urls"][0]["url"] == "https://example.com/docs"
    get_settings.cache_clear()


def test_api_extract_structured_endpoint(tmp_path, monkeypatch) -> None:
    from omnisearch.services.acquisition import AcquiredDocument

    monkeypatch.setenv(
        "OMNISEARCH_DATABASE_URL", f"sqlite:///{(tmp_path / 'extract_api.db').as_posix()}"
    )
    monkeypatch.setenv("OMNISEARCH_OBJECT_STORE_PATH", str(tmp_path / "objects"))
    from omnisearch.config import get_settings

    get_settings.cache_clear()
    with TestClient(app) as client:
        stored = app.state.document_repository.store(
            AcquiredDocument(
                url="https://docs.python.org/3/whatsnew/3.12.html",
                final_url="https://docs.python.org/3/whatsnew/3.12.html",
                content_type="text/html",
                acquisition_mode="http",
                text="release: Python 3.12\npep_count: 14\n",
            )
        )
        resp = client.post(
            "/v1/extract-structured",
            json={
                "schema_definition": {
                    "type": "object",
                    "properties": {
                        "release": {"type": "string"},
                        "pep_count": {"type": "integer"},
                    },
                    "required": ["release", "pep_count"],
                },
                "document_ids": [str(stored.document_id)],
                "use_model": False,
                "strict_validation": True,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["data"] == {"release": "Python 3.12", "pep_count": 14}
        assert body["citations"][0]["evidence_level"] == "E1"
    get_settings.cache_clear()


def test_api_interact_page_and_close_session(tmp_path, monkeypatch) -> None:
    from omnisearch.services.acquisition import AcquiredDocument
    from omnisearch.services.interact import PageInteractResult

    monkeypatch.setenv(
        "OMNISEARCH_DATABASE_URL", f"sqlite:///{(tmp_path / 'interact_api.db').as_posix()}"
    )
    from omnisearch.config import get_settings

    get_settings.cache_clear()
    with TestClient(app) as client:
        async def fake_interact(command):
            return PageInteractResult(
                session_id="sess-1",
                backend="patchright",
                final_url=command.url or "https://example.com",
                title="Interactive",
                actions_executed=1,
                action_outputs=[{"index": 0, "type": "click", "status": "ok"}],
                document=AcquiredDocument(
                    url=command.url or "https://example.com",
                    final_url=command.url or "https://example.com",
                    content_type="text/html",
                    acquisition_mode="interact_patchright",
                    text="Updated page content after click.",
                ),
            )

        async def fake_close(session_id: str) -> bool:
            return session_id == "sess-1"

        monkeypatch.setattr(app.state.interactor, "interact", fake_interact)
        monkeypatch.setattr(app.state.interactor, "close", fake_close)
        resp = client.post(
            "/v1/interact-page",
            json={
                "url": "https://example.com",
                "actions": [{"type": "click", "selector": "#more"}],
            },
        )
        assert resp.status_code == 200
        assert resp.json()["session_id"] == "sess-1"

        closed = client.delete("/v1/interact-page/sess-1")
        assert closed.status_code == 200
        assert closed.json() == {"session_id": "sess-1", "closed": True}

        unsafe_map = client.post("/v1/map-site", json={"seed_url": "http://127.0.0.1:8000"})
        assert unsafe_map.status_code == 422
    get_settings.cache_clear()


def test_api_search_uses_smart_default_sources_when_omitted(tmp_path, monkeypatch) -> None:
    from omnisearch.services.search import QuickSearchResponse

    monkeypatch.setenv(
        "OMNISEARCH_DATABASE_URL", f"sqlite:///{(tmp_path / 'search_api.db').as_posix()}"
    )
    from omnisearch.config import get_settings

    get_settings.cache_clear()
    with TestClient(app) as client:
        recorded: list[list[str]] = []

        async def fake_search(command):
            recorded.append(list(command.sources))
            return QuickSearchResponse(query=command.query, results=[], failures=[])

        monkeypatch.setattr(app.state.search_service, "search", fake_search)
        omitted = client.post("/v1/search", json={"query": "site:item.jd.com 机械键盘"})
        assert omitted.status_code == 200
        explicit = client.post(
            "/v1/search", json={"query": "site:item.jd.com 机械键盘", "sources": ["arxiv"]}
        )
        assert explicit.status_code == 200
        assert recorded == [["keenable", "google", "duckduckgo"], ["arxiv"]]
    get_settings.cache_clear()


def test_settings_and_runtime_disable_background_ego_fallback_by_default(
    tmp_path, monkeypatch
) -> None:
    from omnisearch.config import Settings, get_settings
    from omnisearch.runtime import build_runtime

    monkeypatch.delenv("OMNISEARCH_EGO_FALLBACK_ENABLED", raising=False)
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{(tmp_path / 'runtime_defaults.db').as_posix()}",
        runtime_dir=tmp_path / "runtime",
        chrome_user_data_dir=tmp_path / "chrome",
        ego_script_dir=tmp_path / "ego-scripts",
        object_store_path=tmp_path / "objects",
        sticky_proxy_enabled=False,
        camoufox_enabled=False,
    )
    assert settings.ego_fallback_enabled is False
    engine = build_runtime(settings)
    try:
        assert engine.acquisition.ego_fallback_enabled is False
        assert engine.interactor.prefer_ego_auto is False
        checked = 0
        for adapter in engine.search._adapters.values():
            target = getattr(adapter, "fallback", adapter)
            target = getattr(target, "fallback", target)
            if hasattr(target, "ego_fallback_enabled"):
                assert target.ego_fallback_enabled is False
                checked += 1
        assert checked == 7
    finally:
        engine.close()
        get_settings.cache_clear()
