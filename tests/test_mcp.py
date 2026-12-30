import sqlite3

import pytest
from mcp import Client

from omnisearch.apps.mcp import server
from omnisearch.config import get_settings
from omnisearch.domain.enums import ResearchStatus
from omnisearch.domain.models import ResearchBudget, ResearchCreate
from omnisearch.runtime import build_runtime


@pytest.mark.asyncio
async def test_mcp_exposes_agent_first_tools(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OMNISEARCH_DATABASE_URL", f"sqlite:///{(tmp_path / 'mcp.db').as_posix()}")
    monkeypatch.setenv("OMNISEARCH_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("OMNISEARCH_CHROME_USER_DATA_DIR", str(tmp_path / "chrome-profile"))
    monkeypatch.setenv("OMNISEARCH_EGO_SCRIPT_DIR", str(tmp_path / "ego-scripts"))
    monkeypatch.setenv("OMNISEARCH_OBJECT_STORE_PATH", str(tmp_path / "objects"))
    get_settings.cache_clear()
    server._runtime = None

    async with Client(server.mcp) as client:
        listed = await client.list_tools()
        names = {tool.name for tool in listed.tools}
        assert {
            "search",
            "search_batch",
            "search_sources",
            "merge_search_results",
            "research_start",
            "research_continue",
            "research_cancel",
            "research_status",
            "research_get_result",
            "fetch_page",
            "fetch_batch",
            "crawl_site",
            "map_site",
            "extract_structured",
            "interact_page",
            "close_interact_session",
            "get_document",
            "search_documents",
            "list_sources",
            "get_evidence",
            "verify_claim",
            "get_source_health",
            "get_provider_diagnostics",
            "evaluate_search_quality",
        } <= names
        research_tool = next(tool for tool in listed.tools if tool.name == "research_start")
        assert {"sub_questions", "queries"} <= set(research_tool.input_schema["properties"])
        result = await client.call_tool("list_sources", {})
        source_ids = {item["source_id"] for item in result.structured_content["result"]}
        assert {"google", "duckduckgo", "github", "arxiv", "crossref", "openalex"} <= source_ids
        assert "semantic_scholar" not in source_ids
        assert "reddit" not in source_ids
        assert "x" not in source_ids
        assert "youtube" in source_ids

    assert server._runtime is not None
    server._runtime.close()
    server._runtime = None


@pytest.mark.asyncio
async def test_mcp_merges_agent_and_omnisearch_discoveries() -> None:
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "merge_search_results",
            {
                "results": [
                    {
                        "discovery_path": "omnisearch",
                        "source_id": "crossref",
                        "title": "A shared paper",
                        "url": "https://doi.org/10.1000/example?utm_source=omni",
                        "query": "shared paper",
                        "external_identifiers": {"doi": "10.1000/example"},
                    },
                    {
                        "discovery_path": "agent_builtin",
                        "source_id": "openai_web_search",
                        "title": "A shared paper",
                        "url": "https://publisher.example/paper",
                        "query": "shared paper publication",
                        "external_identifiers": {"doi": "10.1000/example"},
                    },
                ]
            },
        )
        payload = result.structured_content
        assert payload["input_count"] == 2
        assert payload["unique_count"] == 1
        assert payload["duplicates_removed"] == 1
        assert payload["results"][0]["discovery_paths"] == [
            "omnisearch",
            "agent_builtin",
        ]
        assert len(payload["results"][0]["queries"]) == 2


@pytest.mark.asyncio
async def test_mcp_merges_three_discovery_paths() -> None:
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "merge_search_results",
            {
                "results": [
                    {
                        "discovery_path": "omnisearch",
                        "source_id": "arxiv",
                        "title": "Shared preprint",
                        "url": "https://arxiv.org/abs/2501.00001?ref=omni",
                        "query": "shared preprint arxiv",
                        "external_identifiers": {"arxiv": "2501.00001"},
                    },
                    {
                        "discovery_path": "agent_builtin",
                        "source_id": "antigravity_search_web",
                        "title": "Shared preprint",
                        "url": "https://arxiv.org/abs/2501.00001",
                        "query": "shared preprint overview",
                    },
                    {
                        "discovery_path": "agent_browser",
                        "source_id": "antigravity_browser",
                        "title": "Shared preprint live page",
                        "url": "https://arxiv.org/abs/2501.00001#abstract",
                        "query": "interactive browser check",
                    },
                ]
            },
        )
        payload = result.structured_content
        assert payload["input_count"] == 3
        assert payload["unique_count"] == 1
        assert payload["duplicates_removed"] == 2
        assert payload["results"][0]["discovery_paths"] == [
            "omnisearch",
            "agent_builtin",
            "agent_browser",
        ]
        assert len(payload["results"][0]["queries"]) == 3


def test_agent_can_supply_complete_research_plan(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(
        "OMNISEARCH_DATABASE_URL", f"sqlite:///{(tmp_path / 'agent-plan.db').as_posix()}"
    )
    monkeypatch.setenv("OMNISEARCH_RUNTIME_DIR", str(tmp_path / "runtime"))
    get_settings.cache_clear()
    engine = build_runtime()
    try:
        sub_questions = [
            server.AgentSubQuestion(
                key="principle",
                objective="Confirm the published watermark mechanism",
                categories={"web", "academic"},
                evidence_requirements=["primary source"],
            ),
            server.AgentSubQuestion(
                key="implementation",
                objective="Find open-source implementations",
                categories={"code"},
                depends_on=["principle"],
            ),
        ]
        queries = [
            server.AgentPlannedQuery(
                sub_question_key="principle",
                language="en",
                query="audio watermark mechanism paper",
                sources=["arxiv", "crossref"],
            ),
            server.AgentPlannedQuery(
                sub_question_key="implementation",
                language="en",
                query="audio watermark detector open source",
                sources=["github"],
            ),
        ]
        plan = server._build_agent_plan(
            engine,
            "Research audio watermark detection",
            "en",
            ResearchBudget(max_queries=10),
            sub_questions,
            queries,
        )
        assert len(plan.sub_questions) == 2
        assert plan.sub_questions[1].depends_on == [plan.sub_questions[0].id]
        assert plan.queries[0].sources[:2] == ["arxiv", "crossref"]
        assert {item.value for item in engine.research.planner.channel_coverage(plan)} == {
            "api",
            "browser",
        }
        task = engine.coordinator.create(
            ResearchCreate(
                question=plan.question,
                original_language=plan.original_language,
                budget=plan.budget,
            )
        )
        engine.repository.apply_plan(task.id, plan)
        restored = engine.coordinator.get(task.id)
        persisted_plan = engine.repository.load_plan(task.id)
        assert restored.status is ResearchStatus.PLANNED
        assert len(persisted_plan.queries) == 2
    finally:
        engine.close()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_research_start_invalid_source_leaves_no_orphan_draft_task(
    tmp_path, monkeypatch
) -> None:
    db_file = tmp_path / "mcp.db"
    monkeypatch.setenv("OMNISEARCH_DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
    monkeypatch.setenv("OMNISEARCH_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("OMNISEARCH_CHROME_USER_DATA_DIR", str(tmp_path / "chrome-profile"))
    monkeypatch.setenv("OMNISEARCH_EGO_SCRIPT_DIR", str(tmp_path / "ego-scripts"))
    monkeypatch.setenv("OMNISEARCH_OBJECT_STORE_PATH", str(tmp_path / "objects"))
    get_settings.cache_clear()
    engine = build_runtime()
    monkeypatch.setattr(server, "_runtime", engine)
    try:
        sub_questions = [
            server.AgentSubQuestion(key="overview", objective="Verify official sources"),
        ]
        queries = [
            server.AgentPlannedQuery(
                sub_question_key="overview",
                language="en",
                query="python asyncio documentation",
                sources=["browser"],
            ),
        ]
        with pytest.raises(ValueError) as raised:
            await server.research_start(
                question="Python asyncio documentation",
                sub_questions=sub_questions,
                queries=queries,
            )
        assert "valid configured sources" in str(raised.value)
        with sqlite3.connect(db_file) as connection:
            count = connection.execute("SELECT COUNT(*) FROM research_tasks").fetchone()[0]
        assert count == 0
    finally:
        server._runtime = None
        engine.close()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_mcp_diagnostics_runtime_and_research_start_normalizes_aliases(
    tmp_path, monkeypatch
) -> None:
    db_file = tmp_path / "mcp_alias.db"
    monkeypatch.setenv("OMNISEARCH_DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
    monkeypatch.setenv("OMNISEARCH_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("OMNISEARCH_CHROME_USER_DATA_DIR", str(tmp_path / "chrome-profile"))
    monkeypatch.setenv("OMNISEARCH_EGO_SCRIPT_DIR", str(tmp_path / "ego-scripts"))
    monkeypatch.setenv("OMNISEARCH_OBJECT_STORE_PATH", str(tmp_path / "objects"))
    get_settings.cache_clear()
    engine = build_runtime()
    monkeypatch.setattr(server, "_runtime", engine)
    try:
        diag = server.get_provider_diagnostics()
        assert "runtime" in diag
        assert "browser_pools" in diag["runtime"]
        assert "doh_cache" in diag["runtime"]

        sub_questions = [
            server.AgentSubQuestion(key="docs", objective="Find official docs and code"),
        ]
        queries = [
            server.AgentPlannedQuery(
                sub_question_key="docs",
                language="en",
                query="python asyncio",
                sources=["google_browser", "gh"],
            ),
        ]
        started = await server.research_start(
            question="Python asyncio",
            sub_questions=sub_questions,
            queries=queries,
        )
        assert started["status"] == "scheduled"
        persisted = engine.repository.load_plan(engine.coordinator.get(started["research_id"]).id)
        assert persisted.queries[0].sources == ["google", "github"]
    finally:
        for task in list(server._background_tasks):
            task.cancel()
        server._background_tasks.clear()
        server._runtime = None
        engine.close()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_mcp_map_site_calls_runtime_mapper(tmp_path, monkeypatch) -> None:
    from omnisearch.services.site_map import MappedUrl, SiteMapReport

    db_url = f"sqlite:///{(tmp_path / 'mcp_map.db').as_posix()}"
    monkeypatch.setenv("OMNISEARCH_DATABASE_URL", db_url)
    monkeypatch.setenv("OMNISEARCH_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("OMNISEARCH_CHROME_USER_DATA_DIR", str(tmp_path / "chrome-profile"))
    monkeypatch.setenv("OMNISEARCH_EGO_SCRIPT_DIR", str(tmp_path / "ego-scripts"))
    monkeypatch.setenv("OMNISEARCH_OBJECT_STORE_PATH", str(tmp_path / "objects"))
    get_settings.cache_clear()
    engine = build_runtime()
    monkeypatch.setattr(server, "_runtime", engine)

    async def fake_map(command):
        return SiteMapReport(
            seed_url=command.seed_url,
            urls=[
                MappedUrl(
                    url="https://example.com/guide",
                    source="sitemap",
                    relevance_score=0.9,
                )
            ],
            sitemaps_checked=["https://example.com/sitemap.xml"],
            total_discovered=1,
            skipped_by_robots=0,
            stopped_reason="exhausted",
        )

    monkeypatch.setattr(engine.site_mapper, "map", fake_map)
    try:
        async with Client(server.mcp) as client:
            result = await client.call_tool(
                "map_site",
                {"seed_url": "https://example.com", "search": "guide"},
            )
            assert result.structured_content["urls"][0]["url"] == "https://example.com/guide"
    finally:
        server._runtime = None
        engine.close()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_mcp_extract_structured_persisted_document(tmp_path, monkeypatch) -> None:
    from omnisearch.services.acquisition import AcquiredDocument

    db_url = f"sqlite:///{(tmp_path / 'mcp_extract.db').as_posix()}"
    monkeypatch.setenv("OMNISEARCH_DATABASE_URL", db_url)
    monkeypatch.setenv("OMNISEARCH_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("OMNISEARCH_CHROME_USER_DATA_DIR", str(tmp_path / "chrome-profile"))
    monkeypatch.setenv("OMNISEARCH_EGO_SCRIPT_DIR", str(tmp_path / "ego-scripts"))
    monkeypatch.setenv("OMNISEARCH_OBJECT_STORE_PATH", str(tmp_path / "objects"))
    get_settings.cache_clear()
    engine = build_runtime()
    monkeypatch.setattr(server, "_runtime", engine)
    stored = engine.documents.store(
        AcquiredDocument(
            url="https://github.com/example/repo",
            final_url="https://github.com/example/repo",
            content_type="text/markdown",
            acquisition_mode="http",
            text="language: Python\nstars: 4200\n",
        )
    )
    try:
        async with Client(server.mcp) as client:
            result = await client.call_tool(
                "extract_structured",
                {
                    "schema_definition": {
                        "type": "object",
                        "properties": {
                            "language": {"type": "string"},
                            "stars": {"type": "integer"},
                        },
                    },
                    "document_ids": [str(stored.document_id)],
                    "use_model": False,
                },
            )
            payload = result.structured_content
            assert payload["data"] == {"language": "Python", "stars": 4200}
            assert payload["citations"][0]["evidence_level"] == "E1"
    finally:
        server._runtime = None
        engine.close()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_mcp_interact_page_and_close_session(tmp_path, monkeypatch) -> None:
    from omnisearch.services.acquisition import AcquiredDocument
    from omnisearch.services.interact import PageInteractResult

    db_url = f"sqlite:///{(tmp_path / 'mcp_interact.db').as_posix()}"
    monkeypatch.setenv("OMNISEARCH_DATABASE_URL", db_url)
    monkeypatch.setenv("OMNISEARCH_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("OMNISEARCH_CHROME_USER_DATA_DIR", str(tmp_path / "chrome-profile"))
    monkeypatch.setenv("OMNISEARCH_EGO_SCRIPT_DIR", str(tmp_path / "ego-scripts"))
    monkeypatch.setenv("OMNISEARCH_OBJECT_STORE_PATH", str(tmp_path / "objects"))
    get_settings.cache_clear()
    engine = build_runtime()
    monkeypatch.setattr(server, "_runtime", engine)

    async def fake_interact(command):
        return PageInteractResult(
            session_id="mcp-sess-1",
            backend="ego",
            final_url=command.url or "https://example.com",
            title="Done",
            actions_executed=1,
            action_outputs=[{"index": 0, "type": "scroll", "status": "ok"}],
            document=AcquiredDocument(
                url=command.url or "https://example.com",
                final_url=command.url or "https://example.com",
                content_type="text/html",
                acquisition_mode="interact_ego",
                text="Scrolled page content.",
            ),
        )

    async def fake_close(session_id: str) -> bool:
        return session_id == "mcp-sess-1"

    monkeypatch.setattr(engine.interactor, "interact", fake_interact)
    monkeypatch.setattr(engine.interactor, "close", fake_close)
    try:
        async with Client(server.mcp) as client:
            res = await client.call_tool(
                "interact_page",
                {
                    "url": "https://example.com",
                    "actions": [{"type": "scroll", "delta_y": 500}],
                },
            )
            assert res.structured_content["session_id"] == "mcp-sess-1"
            closed = await client.call_tool(
                "close_interact_session",
                {"session_id": "mcp-sess-1"},
            )
            assert closed.structured_content == {"session_id": "mcp-sess-1", "closed": True}
    finally:
        server._runtime = None
        engine.close()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_mcp_serve_calls_runtime_aclose_on_shutdown(monkeypatch) -> None:
    import argparse

    closed = 0

    class _FakeRuntime:
        async def aclose(self) -> None:
            nonlocal closed
            closed += 1

    async def fake_stdio() -> None:
        return None

    monkeypatch.setattr(server, "_runtime", _FakeRuntime())
    monkeypatch.setattr(server.mcp, "run_stdio_async", fake_stdio)
    await server._serve_mcp(argparse.Namespace(transport="stdio", host="127.0.0.1", port=8010))
    assert closed == 1
    assert server._runtime is None


@pytest.mark.asyncio
async def test_build_mcp_server_lite_profile_exposes_core_plus_gateway_and_keeps_full_intact() -> (
    None
):
    import json

    full_server = server.build_mcp_server("full")
    lite_server = server.build_mcp_server("lite")
    assert full_server is server.mcp

    async with Client(full_server) as full_client:
        full_tools = (await full_client.list_tools()).tools
    async with Client(lite_server) as lite_client:
        lite_tools = (await lite_client.list_tools()).tools
        listed_adv = await lite_client.call_tool("call_advanced_tool", {"tool_name": "list"})
        crawl_only = await lite_client.call_tool(
            "call_advanced_tool",
            {"tool_name": "list", "arguments": {"tool": "crawl_site"}},
        )
        merged = await lite_client.call_tool(
            "call_advanced_tool",
            {
                "tool_name": "merge_search_results",
                "arguments": {
                    "results": [
                        {
                            "discovery_path": "omnisearch",
                            "source_id": "arxiv",
                            "title": "Shared preprint",
                            "url": "https://arxiv.org/abs/2501.00001",
                            "external_identifiers": {"arxiv": "2501.00001"},
                        },
                        {
                            "discovery_path": "agent_builtin",
                            "source_id": "builtin",
                            "title": "Shared preprint",
                            "url": "https://arxiv.org/abs/2501.00001?ref=web",
                        },
                    ]
                },
            },
        )
        bad_name = await lite_client.call_tool(
            "call_advanced_tool", {"tool_name": "does_not_exist"}
        )
        recursive_name = await lite_client.call_tool(
            "call_advanced_tool", {"tool_name": "call_advanced_tool"}
        )

    assert len(full_tools) == 24
    expected_lite = set(server.LITE_MCP_TOOLS) | {"call_advanced_tool"}
    assert {tool.name for tool in lite_tools} == expected_lite
    assert len(lite_tools) == 11

    adv_payload = listed_adv.structured_content
    assert adv_payload["count"] == 14
    expected_adv = {tool.name for tool in full_tools} - set(server.LITE_MCP_TOOLS)
    assert {item["name"] for item in adv_payload["advanced_tools"]} == expected_adv

    crawl_payload = crawl_only.structured_content
    assert crawl_payload["count"] == 1
    assert crawl_payload["advanced_tools"][0]["name"] == "crawl_site"
    assert "seed_url" in crawl_payload["advanced_tools"][0]["input_schema"]["properties"]

    assert merged.structured_content["tool_name"] == "merge_search_results"
    assert merged.structured_content["result"]["unique_count"] == 1
    assert bad_name.is_error is True
    assert recursive_name.is_error is True

    full_bytes = len(
        json.dumps(
            [tool.model_dump(mode="json", exclude_none=True) for tool in full_tools],
            separators=(",", ":"),
        )
    )
    lite_bytes = len(
        json.dumps(
            [tool.model_dump(mode="json", exclude_none=True) for tool in lite_tools],
            separators=(",", ":"),
        )
    )
    assert lite_bytes < full_bytes * 0.56

    with pytest.raises(ValueError, match="unsupported MCP profile"):
        server.build_mcp_server("invalid")


@pytest.mark.asyncio
async def test_mcp_serve_lite_profile_runs_profiled_server_and_closes_runtime(
    monkeypatch,
) -> None:
    import argparse

    seen: dict[str, object] = {}
    closed = 0

    class _FakeRuntime:
        async def aclose(self) -> None:
            nonlocal closed
            closed += 1

    original_builder = server.build_mcp_server

    def tracking_builder(profile: str = "full"):
        built = original_builder(profile)
        seen["profile"] = profile
        seen["tools"] = {tool.name for tool in built._tool_manager.list_tools()}

        async def fake_stdio() -> None:
            seen["ran"] = True

        monkeypatch.setattr(built, "run_stdio_async", fake_stdio)
        return built

    monkeypatch.setattr(server, "_runtime", _FakeRuntime())
    monkeypatch.setattr(server, "build_mcp_server", tracking_builder)
    await server._serve_mcp(
        argparse.Namespace(transport="stdio", host="127.0.0.1", port=8010, profile="lite")
    )
    assert seen["profile"] == "lite"
    assert seen["tools"] == set(server.LITE_MCP_TOOLS) | {"call_advanced_tool"}
    assert seen["ran"] is True
    assert closed == 1
    assert server._runtime is None


@pytest.mark.asyncio
async def test_mcp_lite_interact_page_closes_session_with_empty_actions(
    tmp_path, monkeypatch
) -> None:
    from omnisearch.services.acquisition import AcquiredDocument
    from omnisearch.services.interact import PageInteractResult

    db_url = f"sqlite:///{(tmp_path / 'mcp_lite_interact.db').as_posix()}"
    monkeypatch.setenv("OMNISEARCH_DATABASE_URL", db_url)
    monkeypatch.setenv("OMNISEARCH_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("OMNISEARCH_CHROME_USER_DATA_DIR", str(tmp_path / "chrome-profile"))
    monkeypatch.setenv("OMNISEARCH_EGO_SCRIPT_DIR", str(tmp_path / "ego-scripts"))
    monkeypatch.setenv("OMNISEARCH_OBJECT_STORE_PATH", str(tmp_path / "objects"))
    get_settings.cache_clear()
    engine = build_runtime()
    monkeypatch.setattr(server, "_runtime", engine)

    seen: dict[str, object] = {}

    async def fake_interact(command):
        seen["session_id"] = command.session_id
        seen["actions"] = command.actions
        seen["close_session"] = command.close_session
        return PageInteractResult(
            session_id=command.session_id or "lite-sess-1",
            backend="ego",
            final_url="https://example.com",
            title="Closed",
            actions_executed=0,
            action_outputs=[],
            document=AcquiredDocument(
                url="https://example.com",
                final_url="https://example.com",
                content_type="text/html",
                acquisition_mode="interact_ego",
                text="Closed.",
            ),
        )

    monkeypatch.setattr(engine.interactor, "interact", fake_interact)
    try:
        async with Client(server.build_mcp_server("lite")) as client:
            res = await client.call_tool(
                "interact_page",
                {"session_id": "lite-sess-1", "actions": [], "close_session": True},
            )
            assert res.structured_content["session_id"] == "lite-sess-1"
            assert seen == {"session_id": "lite-sess-1", "actions": [], "close_session": True}
    finally:
        server._runtime = None
        engine.close()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_mcp_smart_default_source_routing_and_gateway_aliases(
    tmp_path, monkeypatch
) -> None:
    from omnisearch.services.search import QuickSearchResponse

    db_url = f"sqlite:///{(tmp_path / 'mcp_route.db').as_posix()}"
    monkeypatch.setenv("OMNISEARCH_DATABASE_URL", db_url)
    monkeypatch.setenv("OMNISEARCH_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("OMNISEARCH_CHROME_USER_DATA_DIR", str(tmp_path / "chrome-profile"))
    monkeypatch.setenv("OMNISEARCH_EGO_SCRIPT_DIR", str(tmp_path / "ego-scripts"))
    monkeypatch.setenv("OMNISEARCH_OBJECT_STORE_PATH", str(tmp_path / "objects"))
    get_settings.cache_clear()
    engine = build_runtime()
    monkeypatch.setattr(server, "_runtime", engine)

    recorded: list[tuple[str, list[str]]] = []

    async def fake_search(command):
        recorded.append((command.query, list(command.sources)))
        return QuickSearchResponse(query=command.query, results=[], failures=[])

    monkeypatch.setattr(engine.search, "search", fake_search)
    try:
        async with Client(server.mcp) as client:
            await client.call_tool("search", {"query": "site:item.jd.com 机械键盘"})
            await client.call_tool("search", {"query": "Python asyncio library"})
            await client.call_tool("search", {"query": "attention is all you need paper arxiv"})
            await client.call_tool(
                "search_batch",
                {"queries": ["site:item.jd.com 价格", "astral-sh/ruff python"]},
            )
        async with Client(server.build_mcp_server("lite")) as lite_client:
            aliased = await lite_client.call_tool(
                "call_advanced_tool",
                {"tool_name": "web_search", "arguments": {"query": "site:item.jd.com 键盘"}},
            )
            assert aliased.structured_content["tool_name"] == "search"

        assert recorded[0][1] == ["keenable", "google", "duckduckgo"]
        assert "github" in recorded[1][1]
        assert "arxiv" not in recorded[1][1]
        assert {"openalex", "crossref", "arxiv"} <= set(recorded[2][1])
        assert recorded[3][1] == ["keenable", "google", "duckduckgo"]
        assert "github" in recorded[4][1]
        assert recorded[5][1] == ["keenable", "google", "duckduckgo"]
    finally:
        server._runtime = None
        engine.close()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_mcp_fetch_page_and_interact_page_wrap_errors_as_tool_error(
    tmp_path, monkeypatch
) -> None:
    from omnisearch.fetchers import FetchPolicyError
    from omnisearch.services.acquisition import AcquisitionError

    db_url = f"sqlite:///{(tmp_path / 'mcp_err.db').as_posix()}"
    monkeypatch.setenv("OMNISEARCH_DATABASE_URL", db_url)
    monkeypatch.setenv("OMNISEARCH_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("OMNISEARCH_CHROME_USER_DATA_DIR", str(tmp_path / "chrome-profile"))
    monkeypatch.setenv("OMNISEARCH_EGO_SCRIPT_DIR", str(tmp_path / "ego-scripts"))
    monkeypatch.setenv("OMNISEARCH_OBJECT_STORE_PATH", str(tmp_path / "objects"))
    get_settings.cache_clear()
    engine = build_runtime()
    monkeypatch.setattr(server, "_runtime", engine)

    next_error: list[Exception] = [
        FetchPolicyError("robots.txt disallows OmniSearch"),
        AcquisitionError("HTTP 404"),
    ]

    async def failing_fetch(command):
        raise next_error.pop(0)

    monkeypatch.setattr(engine.acquisition, "fetch", failing_fetch)
    try:
        async with Client(server.mcp) as client:
            robots_res = await client.call_tool("fetch_page", {"url": "https://example.com/private"})
            assert robots_res.is_error is True
            assert "FetchPolicyError" in robots_res.content[0].text

            acq_res = await client.call_tool("fetch_page", {"url": "https://example.com/missing"})
            assert acq_res.is_error is True
            assert "AcquisitionError" in acq_res.content[0].text

            bad_url = await client.call_tool("fetch_page", {"url": "not-a-url"})
            assert bad_url.is_error is True
            assert "ValidationError" in bad_url.content[0].text

            interact_res = await client.call_tool(
                "interact_page",
                {"url": "https://example.com", "actions": [{"type": "click"}]},
            )
            assert interact_res.is_error is True
            assert "ValidationError" in interact_res.content[0].text
    finally:
        server._runtime = None
        engine.close()
        get_settings.cache_clear()
