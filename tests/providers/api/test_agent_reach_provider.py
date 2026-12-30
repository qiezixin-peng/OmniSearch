import json
from pathlib import Path
from uuid import uuid4

import pytest

from omnisearch.domain.enums import Channel
from omnisearch.domain.models import SearchRequest, SearchResult
from omnisearch.providers.api.agent_reach import (
    AgentReachAdapter,
    _map_error,
    is_active_agent_reach_url,
    is_agent_reach_channel_active,
    is_agent_reach_url,
)
from omnisearch.providers.base import ProviderError


@pytest.mark.asyncio
async def test_agent_reach_bilibili_and_v2ex_search(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(_exe: str, args: list[str], _timeout: float) -> dict:
        calls.append(args)
        if args[0] == "bilibili":
            return json.loads(
                json.dumps(
                    {
                        "schema_version": 1,
                        "ok": True,
                        "channel": "bilibili",
                        "action": "search",
                        "backend": "bili-cli",
                        "items": [
                            {
                                "title": "Rust 教程",
                                "url": "https://www.bilibili.com/video/BV1hp4y1k7SV",
                                "author": "软件工艺师",
                                "raw": {"bvid": "BV1hp4y1k7SV", "id": "BV1hp4y1k7SV"},
                            },
                            {"title": "无链接", "url": None, "author": "skip"},
                        ],
                    }
                )
            )
        return {
            "schema_version": 1,
            "ok": True,
            "channel": "v2ex",
            "action": "hot",
            "backend": "v2ex-api",
            "items": [
                {"title": "AI 搜索架构", "url": "https://www.v2ex.com/t/1", "text": "讨论"},
                {"title": "买车建议", "url": "https://www.v2ex.com/t/2", "text": "SU7"},
            ],
        }

    monkeypatch.setattr("omnisearch.providers.api.agent_reach._run_agent_reach_sync", fake_run)
    bili = AgentReachAdapter(
        source_id="bilibili",
        adapter_id="bilibili_agent_reach",
        channel="bilibili",
        result_type="video",
        search_capabilities={"video"},
        executable="dummy",
    )
    bili.executable = "dummy"
    res = [item async for item in bili.search(SearchRequest(query_id=uuid4(), query="Rust"))]
    assert len(res) == 1
    assert res[0].external_identifiers["bilibili_bvid"] == "BV1hp4y1k7SV"
    assert calls[0][:3] == ["bilibili", "search", "Rust"]

    v2 = AgentReachAdapter(
        source_id="v2ex",
        adapter_id="v2ex_agent_reach",
        channel="v2ex",
        result_type="post",
        search_capabilities={"post"},
        executable="dummy",
    )
    v2.executable = "dummy"
    v2_res = [item async for item in v2.search(SearchRequest(query_id=uuid4(), query="AI"))]
    assert len(v2_res) == 1
    assert v2_res[0].title == "AI 搜索架构"
    assert calls[1][:2] == ["v2ex", "hot"]

    node_res = [
        item async for item in v2.search(SearchRequest(query_id=uuid4(), query="node:python"))
    ]
    assert len(node_res) == 2
    assert calls[2][:3] == ["v2ex", "node", "python"]


@pytest.mark.parametrize(
    ("code", "want_code", "want_retry"),
    [
        ("NEED_LOGIN", "AUTH_REQUIRED", False),
        ("NEED_SETUP", "NOT_CONFIGURED", False),
        ("RATE_LIMITED", "RATE_LIMITED", True),
        ("PLATFORM_BLOCKED", "PLATFORM_BLOCKED", False),
        ("TIMEOUT", "TIMEOUT", True),
        ("NOT_FOUND", "NOT_FOUND", False),
        ("BAD_INPUT", "INVALID_REQUEST", False),
    ],
)
def test_agent_reach_error_mapping(code: str, want_code: str, want_retry: bool) -> None:
    err = _map_error({"code": code, "message": "boom", "hint": "try this"})
    assert isinstance(err, ProviderError)
    assert err.code == want_code
    assert err.retryable is want_retry


def test_is_agent_reach_url() -> None:
    assert is_agent_reach_url("https://www.bilibili.com/video/BV1hp4y1k7SV") is True
    assert is_agent_reach_url("https://www.v2ex.com/t/1268790") is True
    assert is_agent_reach_url("https://www.xiaohongshu.com/explore/123") is True
    assert is_agent_reach_url("https://example.com") is False


def test_agent_reach_state_detection(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps(
            {"channels": {"xueqiu": {"status": "installed"}}, "removed_defaults": ["bilibili"]}
        ),
        encoding="utf-8",
    )
    assert is_agent_reach_channel_active("bilibili", state_file) is False
    assert is_agent_reach_channel_active("v2ex", state_file) is True
    assert is_agent_reach_channel_active("xiaohongshu", state_file) is False
    assert is_agent_reach_channel_active("xueqiu", state_file) is True
    assert is_active_agent_reach_url("https://www.xiaohongshu.com/explore/1", state_file) is False
    assert is_active_agent_reach_url("https://www.v2ex.com/t/1268790", state_file) is True

    missing = tmp_path / "missing.json"
    assert is_agent_reach_channel_active("bilibili", missing) is True
    assert is_agent_reach_channel_active("xiaohongshu", missing) is False


@pytest.mark.asyncio
async def test_v2ex_hot_cache_and_historical_fallback(tmp_path: Path, monkeypatch) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps({"channels": {}, "removed_defaults": []}), encoding="utf-8"
    )
    calls = 0

    def fake_run(_exe: str, _args: list[str], _timeout: float) -> dict:
        nonlocal calls
        calls += 1
        return {
            "schema_version": 1,
            "ok": True,
            "channel": "v2ex",
            "action": "hot",
            "backend": "v2ex-api",
            "items": [
                {"title": "Go 1.24 讨论", "url": "https://www.v2ex.com/t/100", "text": "性能"},
                {"title": "周末爬山", "url": "https://www.v2ex.com/t/101", "text": "天气好"},
            ],
        }

    class FakeFallback:
        is_configured = True

        def __init__(self) -> None:
            self.seen_domain = ""

        async def search(self, req: SearchRequest):
            self.seen_domain = req.domain or ""
            yield SearchResult(
                source_id="keenable",
                adapter_id="keenable_api",
                channel=Channel.API,
                result_type="web_page",
                title="Tailscale DERP 自建教程",
                url="https://www.v2ex.com/t/999888",
            )

    monkeypatch.setattr("omnisearch.providers.api.agent_reach._run_agent_reach_sync", fake_run)
    fb = FakeFallback()
    v2 = AgentReachAdapter(
        source_id="v2ex",
        adapter_id="v2ex_agent_reach",
        channel="v2ex",
        result_type="post",
        search_capabilities={"post"},
        executable="dummy",
        state_path=state_file,
        v2ex_fallback=fb,
        hot_cache_ttl_seconds=60.0,
    )
    v2.executable = "dummy"
    res1 = [
        item
        async for item in v2.search(SearchRequest(query_id=uuid4(), query="Go", max_results=5))
    ]
    assert len(res1) == 2
    assert fb.seen_domain == "v2ex.com"
    assert res1[1].external_identifiers["v2ex_id"] == "999888"
    assert "fallback_used" not in res1[1].raw_payload
    assert res1[1].raw_payload["v2ex_search_mode"] == "keenable_site_index"

    res2 = [
        item
        async for item in v2.search(SearchRequest(query_id=uuid4(), query="爬山", max_results=5))
    ]
    assert len(res2) >= 1
    assert calls == 1
