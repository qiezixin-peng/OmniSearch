from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from omnisearch.apps.sidecar import create_sidecar_app
from omnisearch.config import Settings
from omnisearch.fetchers.models import FetchedDocument, FetchRequest
from omnisearch.storage.database import Database

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module", autouse=True)
def _build_binaries(tmp_path_factory: pytest.TempPathFactory) -> None:
    global DAEMON_BIN, CLI_BIN, RUST_CORE_BIN
    output = tmp_path_factory.mktemp("parity-bin")
    suffix = ".exe" if os.name == "nt" else ""
    DAEMON_BIN = output / ("omnisearchd" + suffix)
    CLI_BIN = output / ("omnisearch" + suffix)
    crate = REPO_ROOT / "rust" / "omnisearch-core"
    subprocess.run(["cargo", "build", "--locked"], cwd=crate, check=True)
    meta = json.loads(
        subprocess.check_output(
            ["cargo", "metadata", "--format-version", "1", "--no-deps"],
            cwd=crate,
            text=True,
            encoding="utf-8",
        )
    )
    RUST_CORE_BIN = Path(meta["target_directory"]) / "debug" / ("omnisearch-core" + suffix)
    for binary in (DAEMON_BIN, CLI_BIN):
        subprocess.run(["go", "build", "-o", str(binary), "./cmd/" + binary.stem],
                       cwd=REPO_ROOT / "go", check=True)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _base_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    db_path = (tmp_path / "parity.db").as_posix()
    env = {
        **os.environ,
        "OMNISEARCH_ENV": "staging",
        "OMNISEARCH_DATABASE_URL": f"sqlite:///{db_path}",
        "OMNISEARCH_RUNTIME_DIR": str(tmp_path / "runtime"),
        "OMNISEARCH_OBJECT_STORE_PATH": str(tmp_path / "objects"),
        "OMNISEARCH_CHROME_USER_DATA_DIR": str(tmp_path / "chrome"),
        "OMNISEARCH_EGO_SCRIPT_DIR": str(tmp_path / "ego"),
        "OMNISEARCH_STICKY_PROXY_ENABLED": "false",
        "OMNISEARCH_EGO_FALLBACK_ENABLED": "false",
        "OMNISEARCH_RUST_CORE_BINARY": str(RUST_CORE_BIN),
        "OMNISEARCH_SIDECAR_DISABLED": "true",
    }
    env.update(overrides)
    return env


def _wait_health(url: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            resp = httpx.get(url, timeout=1.0)
            if resp.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise AssertionError(f"Service did not become healthy at {url}")


def _stdio_exchange(proc: subprocess.Popen[str], payload: dict[str, Any]) -> dict[str, Any]:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(json.dumps(payload) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, "omnisearchd stdio MCP closed unexpectedly"
    return json.loads(line)


def test_mcp_stdio_full_and_lite_parity(tmp_path: Path) -> None:
    env = _base_env(tmp_path)

    # Build the pre-migration schema with the actual Python ORM.
    db = Database(env["OMNISEARCH_DATABASE_URL"])
    db.create_schema()
    db.engine.dispose()
    with sqlite3.connect(tmp_path / "parity.db") as conn:
        conn.execute(
            "INSERT INTO worker_jobs (id, job_type, payload, status, idempotency_key, "
            "fencing_token, attempts, created_at, updated_at) VALUES "
            "('probe','research','{}','queued','probe',0,0,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
    conn.close()
    full = subprocess.Popen(
        [str(DAEMON_BIN), "mcp", "--transport", "stdio", "--profile", "full"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=str(tmp_path),
    )
    try:
        init = _stdio_exchange(
            full,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
            },
        )
        assert init["result"]["serverInfo"]["name"] == "OmniSearch"
        tools = _stdio_exchange(full, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert len(tools["result"]["tools"]) == 24
        cat = _stdio_exchange(
            full,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "resources/read",
                "params": {"uri": "omnisearch://sources/catalog"},
            },
        )
        parsed_cat = json.loads(cat["result"]["contents"][0]["text"])
        assert len(parsed_cat) >= 20

        def call(name, arguments):
            response = _stdio_exchange(full, {
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })["result"]
            assert not response["isError"], response
            return response["structuredContent"]

        with sqlite3.connect(tmp_path / "parity.db") as conn:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                status = conn.execute(
                    "SELECT status FROM worker_jobs WHERE id='probe'"
                ).fetchone()[0]
                if status == "completed":
                    break
                time.sleep(0.1)
            assert status == "completed"
        conn.close()

        records = [{"source_id": "crossref", "discovery_path": path,
                    "title": "Test", "url": f"https://example.org/{index}",
                    "external_identifiers": {"doi": "10.1000/test"},
                    "snippet": "中文", "query": path, "language": "zh"}
                   for index, path in enumerate(["agent_builtin", "omnisearch"])]
        merged = call("merge_search_results", {"results": records})
        assert merged["unique_count"] == merged["duplicates_removed"] == 1
        assert merged["results"][0]["queries"] == ["agent_builtin", "omnisearch"]
        assert merged["results"][0]["primary"]["snippet"] == "中文"
        plan = call("research_start", {
            "question": "Research compatibility",
            "sub_questions": [{"key": "a", "objective": "Check planned sources"}],
            "queries": [{"sub_question_key": "a", "query": "sample", "language": "en",
                         "sources": ["github", "duckduckgo"]}],
        })
        assert plan["planning_mode"] == "agent_supplied" and plan["job_id"]
        assert plan["channel_sources"] == {"api": ["github"], "browser": ["duckduckgo"]}
        rid = {"research_id": plan["research_id"]}
        state = call("research_status", rid)
        assert state["task"]["sub_questions"][0]["objective"] == "Check planned sources"
        assert "events" in state and "coverage_matrix" in state
        assert "quality" in call("research_get_result", rid)
        assert "evidence" in call("get_evidence", rid)
    finally:
        full.terminate()
        full.wait(timeout=5)

    lite = subprocess.Popen(
        [str(DAEMON_BIN), "mcp", "--transport", "stdio", "--profile", "lite"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=str(tmp_path),
    )
    try:
        tools = _stdio_exchange(lite, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = {t["name"] for t in tools["result"]["tools"]}
        assert len(names) == 11
        assert "call_advanced_tool" in names

        adv_list = _stdio_exchange(
            lite,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "call_advanced_tool", "arguments": {"tool_name": "list"}},
            },
        )
        sc = adv_list["result"]["structuredContent"]
        assert sc["count"] == 14
        assert len(sc["advanced_tools"]) == 14

        verify = _stdio_exchange(
            lite,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "call_advanced_tool",
                    "arguments": {
                        "tool_name": "verify_claim",
                        "arguments": {
                            "claim": "Rust eliminates data races at compile time.",
                            "evidence": [
                                {
                                    "source_id": "github",
                                    "result_type": "repository",
                                    "url": "https://github.com/rust-lang/rust",
                                    "stance": "supports",
                                    "content_length": 2000,
                                },
                                {
                                    "source_id": "arxiv",
                                    "result_type": "paper",
                                    "url": "https://arxiv.org/abs/2401.00001",
                                    "stance": "supports",
                                    "content_length": 3000,
                                },
                            ],
                        },
                    },
                },
            },
        )
        assert not verify["result"]["isError"]
        assert verify["result"]["structuredContent"]["tool_name"] == "verify_claim"
        assert verify["result"]["structuredContent"]["result"]["status"] == "SUPPORTED"

        quality = _stdio_exchange(
            lite,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "call_advanced_tool",
                    "arguments": {
                        "tool_name": "evaluate_search_quality",
                        "arguments": {
                            "retrieved_keys": ["a", "b", "a"],
                            "relevant_keys": ["a", "c"],
                            "k": 2,
                        },
                    },
                },
            },
        )
        assert not quality["result"]["isError"]
        assert quality["result"]["structuredContent"]["tool_name"] == "evaluate_search_quality"
        assert quality["result"]["structuredContent"]["result"]["precision_at_k"] == 0.5

        merged = _stdio_exchange(
            lite,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "call_advanced_tool",
                    "arguments": {
                        "tool_name": "merge_search_results",
                        "arguments": {
                            "results": [
                                {
                                    "source_id": "google",
                                    "discovery_path": "builtin",
                                    "title": "Example",
                                    "url": "https://example.com/item?utm_source=abc",
                                },
                                {
                                    "source_id": "duckduckgo",
                                    "discovery_path": "omnisearch",
                                    "title": "Example Copy",
                                    "url": "https://example.com/item/",
                                },
                            ]
                        },
                    },
                },
            },
        )
        assert not merged["result"]["isError"]
        assert merged["result"]["structuredContent"]["result"]["count"] == 1

        # Alias resolution (batch_search -> search_batch)
        alias = _stdio_exchange(
            lite,
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "call_advanced_tool",
                    "arguments": {
                        "tool_name": "batch_search",
                        "arguments": {"queries": ["rust"], "sources": ["nonexistent_src"]},
                    },
                },
            },
        )
        assert not alias["result"]["isError"]
        assert alias["result"]["structuredContent"]["tool_name"] == "search_batch"
    finally:
        lite.terminate()
        lite.wait(timeout=5)


def test_rest_api_mcp_http_and_cli_sources_parity(tmp_path: Path) -> None:
    api_port = _free_port()
    mcp_port = _free_port()
    api_key = "parity-secret-key"
    env = _base_env(tmp_path, OMNISEARCH_SERVICE_API_KEY=api_key)

    proc = subprocess.Popen(
        [
            str(DAEMON_BIN),
            "serve",
            "--api-port",
            str(api_port),
            "--mcp-port",
            str(mcp_port),
            "--mcp-profile",
            "lite",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=str(tmp_path),
    )
    try:
        api_base = f"http://127.0.0.1:{api_port}"
        mcp_base = f"http://127.0.0.1:{mcp_port}"
        _wait_health(f"{api_base}/health")
        _wait_health(f"{mcp_base}/health")

        headers = {"Authorization": f"Bearer {api_key}"}
        assert httpx.get(f"{api_base}/v1/sources", timeout=3.0).status_code == 401

        gh = httpx.get(f"{api_base}/v1/sources/gh", headers=headers, timeout=3.0)
        assert gh.status_code == 200
        assert gh.json()["source_id"] == "github"

        diag = httpx.get(f"{api_base}/v1/provider-diagnostics", headers=headers, timeout=3.0)
        assert diag.status_code == 200
        assert diag.json()["runtime"]["rust_core"]["available"] is True

        # Strict validation rejects unknown fields with 422
        bad = httpx.post(
            f"{api_base}/v1/research",
            headers=headers,
            json={"question": "valid research topic", "extra_field": 123},
            timeout=3.0,
        )
        assert bad.status_code == 422

        # Research CRUD + 409 transition + events + result
        created = httpx.post(
            f"{api_base}/v1/research",
            headers=headers,
            json={"question": "Rust and Go hybrid architecture"},
            timeout=3.0,
        )
        assert created.status_code == 201
        rid = created.json()["id"]
        assert (
            httpx.post(
                f"{api_base}/v1/research/{rid}/complete", headers=headers, timeout=3.0
            ).status_code
            == 409
        )
        assert (
            httpx.get(
                f"{api_base}/v1/research/{rid}/events", headers=headers, timeout=3.0
            ).status_code
            == 200
        )
        res = httpx.get(f"{api_base}/v1/research/{rid}/result", headers=headers, timeout=3.0)
        assert res.status_code == 200
        assert res.json()["research_id"] == rid

        # SSRF rejection on loopback URL
        ssrf = httpx.post(
            f"{api_base}/v1/fetch-page",
            headers=headers,
            json={"url": "http://127.0.0.1:80/secret"},
            timeout=3.0,
        )
        assert ssrf.status_code == 422

        # MCP Streamable HTTP check
        mcp_resp = httpx.post(
            f"{mcp_base}/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/list",
            },
            timeout=3.0,
        )
        assert mcp_resp.status_code == 200
        assert len(mcp_resp.json()["result"]["tools"]) == 11

        # CLI sources parity vs Python registry
        from omnisearch.providers.catalog import build_default_registry

        py_ids = {s.source_id for s in build_default_registry().list()}
        cli_out = subprocess.check_output(
            [str(CLI_BIN), "sources"],
            env=env,
            cwd=str(tmp_path),
            text=True,
            encoding="utf-8",
            timeout=10,
        )
        go_ids = {s["source_id"] for s in json.loads(cli_out)}
        assert go_ids == py_ids
    finally:
        proc.terminate()
        proc.wait(timeout=5)


class _StubPatchrightFetcher:
    def __init__(self) -> None:
        self.calls: list[FetchRequest] = []

    def pool_stats(self) -> dict[str, Any]:
        return {"active_contexts": 0, "max_contexts": 2}

    async def fetch(self, request: FetchRequest) -> FetchedDocument:
        self.calls.append(request)
        return FetchedDocument(
            url=request.url,
            final_url=request.url,
            mode=request.mode,
            status_code=200,
            content_type="text/html",
            markdown="Rust Sidecar Doc",
            raw_html="<main><h1>Sidecar Doc</h1><p>License: MIT</p></main>",
        )

    async def aclose(self) -> None:
        return None


def test_go_daemon_to_python_sidecar_fts5_and_extract(tmp_path: Path) -> None:
    sidecar_port = _free_port()
    api_port = _free_port()
    mcp_port = _free_port()
    token = "sidecar-parity-token"

    async def _allow_url(_url: str) -> None:
        return None

    async def _stub_interact(**kwargs: Any) -> tuple[dict[str, Any], Any]:
        from omnisearch.services.interact_backends import InteractSession

        sess = InteractSession(
            session_id=kwargs["session_id"],
            backend="patchright",
            last_url=kwargs["url"] or "https://93.184.216.34/docs",
        )
        return (
            {
                "finalUrl": "https://93.184.216.34/docs",
                "title": "OmniSearch 中文文档",
                "contentType": "text/html",
                "html": "<main><h1>OmniSearch 中文文档</h1><p>License: MIT</p></main>",
                "text": "OmniSearch 中文文档\nLicense: MIT",
                "actionOutputs": [{"index": 0, "type": "wait_ms", "status": "ok"}],
            },
            sess,
        )

    settings = Settings(
        runtime_dir=tmp_path / "py-rt",
        chrome_user_data_dir=tmp_path / "py-chrome",
        ego_script_dir=tmp_path / "py-ego",
    )
    app = create_sidecar_app(
        settings=settings,
        host="127.0.0.1",
        port=sidecar_port,
        token=token,
        idle_shutdown_seconds=0,
        patchright_fetcher=_StubPatchrightFetcher(),
        scrapling_fetcher=_StubPatchrightFetcher(),
        camoufox_fetcher=None,
        url_validator=_allow_url,
        patchright_runner=_stub_interact,
    )
    uv_config = uvicorn.Config(app, host="127.0.0.1", port=sidecar_port, log_level="warning")
    uv_server = uvicorn.Server(uv_config)
    thread = threading.Thread(target=uv_server.run, daemon=True)
    thread.start()

    env = _base_env(
        tmp_path,
        OMNISEARCH_SIDECAR_DISABLED="false",
        OMNISEARCH_SIDECAR_URL=f"http://127.0.0.1:{sidecar_port}",
        OMNISEARCH_SIDECAR_TOKEN=token,
    )
    daemon = subprocess.Popen(
        [str(DAEMON_BIN), "serve", "--api-port", str(api_port), "--mcp-port", str(mcp_port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=str(tmp_path),
    )
    try:
        _wait_health(f"http://127.0.0.1:{sidecar_port}/health")
        _wait_health(f"http://127.0.0.1:{api_port}/health")
        api_base = f"http://127.0.0.1:{api_port}"

        interact = httpx.post(
            f"{api_base}/v1/interact-page",
            json={
                "url": "https://93.184.216.34/docs",
                "backend": "patchright",
                "actions": [{"type": "wait_ms", "timeout_ms": 100}],
                "store_document": True,
                "close_session": True,
            },
            timeout=10.0,
        )
        assert interact.status_code == 200, interact.text
        data = interact.json()
        assert data["backend"] == "patchright"
        assert data["actions_executed"] == 1
        assert data["stored"]["document_id"]
        doc_id = data["stored"]["document_id"]

        # FTS5 / chunk search finds Chinese text
        hits = httpx.post(
            f"{api_base}/v1/search-documents",
            json={"query": "中文文档", "limit": 5},
            timeout=5.0,
        )
        assert hits.status_code == 200, hits.text
        assert len(hits.json()) >= 1
        assert hits.json()[0]["document_id"] == doc_id

        # Structured extract via Rust core returns license + evidence offset
        extracted = httpx.post(
            f"{api_base}/v1/extract-structured",
            json={
                "document_ids": [doc_id],
                "schema_definition": {
                    "type": "object",
                    "properties": {"license": {"type": "string"}},
                    "required": ["license"],
                },
                "use_model": False,
            },
            timeout=5.0,
        )
        assert extracted.status_code == 200, extracted.text
        payload = extracted.json()
        assert payload["data"]["license"] == "MIT"
        assert payload["missing_required"] == []
        assert len(payload["citations"]) == 1
        assert payload["citations"][0]["evidence"]["level"] in {"E1", "E2", "E3", "E4", "E5"}
    finally:
        daemon.terminate()
        daemon.wait(timeout=5)
        uv_server.should_exit = True
        thread.join(timeout=5)
