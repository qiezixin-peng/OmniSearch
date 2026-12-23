from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer

from omnisearch.apps.mcp.vnext_tools import (
    _MALFORMED_RESPONSE_ERROR,
    _safe_parse_gateway_response,
    register_advanced_tool_gateway,
    register_vnext_tools,
)
from omnisearch.security import UnsafeUrlError

MALFORMED_CASES: list[tuple[str, Any]] = [
    ("empty_body_str", ""),
    ("empty_body_whitespace", "   \n\t "),
    ("empty_body_bytes", b""),
    ("non_json_text", "<html>bad gateway</html>"),
    ("truncated_json", '{"result": {"ok":'),
    ("missing_result_and_error", {"jsonrpc": "2.0", "id": 1}),
    ("missing_result_and_error_json", '{"jsonrpc": "2.0", "id": "req-1"}'),
    ("result_non_object_str", {"result": "not-an-object"}),
    ("result_non_object_int", {"result": 123}),
    ("result_non_object_list", {"result": ["not", "an", "object"]}),
    ("result_non_object_none", {"result": None}),
    (
        "nested_error_object",
        {
            "error": {
                "code": -32000,
                "message": "upstream gateway failed",
                "data": {"detail": "truncated frame"},
            }
        },
    ),
    (
        "nested_error_object_json",
        '{"error": {"nested": {"reason": "bad upstream response"}}}',
    ),
]


def _assert_standardized_malformed_error(payload: Any) -> None:
    assert isinstance(payload, dict)
    assert set(payload.keys()) == {"error", "details"}
    assert payload["error"] == _MALFORMED_RESPONSE_ERROR
    details = payload["details"]
    assert isinstance(details, str)
    assert details.strip()


def _make_gateway_pair() -> tuple[MCPServer, MCPServer, Any]:
    def sample_tool(query: str = "ok") -> dict[str, Any]:
        return {"query": query}

    source_mcp = MCPServer("source-malformed-test")
    source_mcp.add_tool(sample_tool, name="sample_tool")
    lite_mcp = MCPServer("lite-malformed-test")
    gateway_fn = register_advanced_tool_gateway(lite_mcp, source_mcp, frozenset())
    return lite_mcp, source_mcp, gateway_fn


def _make_vnext_server() -> tuple[MCPServer, SimpleNamespace]:
    fake_runtime = SimpleNamespace(
        site_mapper=SimpleNamespace(map=AsyncMock()),
        structured_extractor=SimpleNamespace(extract=AsyncMock()),
        interactor=SimpleNamespace(interact=AsyncMock(), close=AsyncMock()),
    )
    vnext_mcp = MCPServer("vnext-malformed-test")
    register_vnext_tools(vnext_mcp, lambda: fake_runtime)
    return vnext_mcp, fake_runtime


@pytest.mark.parametrize(
    ("case_id", "raw_payload"),
    MALFORMED_CASES,
    ids=[case_id for case_id, _ in MALFORMED_CASES],
)
@pytest.mark.parametrize("require_envelope", [False, True])
def test_safe_parse_gateway_response_rejects_malformed_shapes(
    case_id: str,
    raw_payload: Any,
    require_envelope: bool,
) -> None:
    del case_id
    parsed, err = _safe_parse_gateway_response(raw_payload, require_envelope=require_envelope)
    assert parsed is None
    _assert_standardized_malformed_error(err)


def test_safe_parse_gateway_response_requires_envelope_on_empty_dict_when_enabled() -> None:
    parsed_plain, err_plain = _safe_parse_gateway_response({}, require_envelope=False)
    assert err_plain is None
    assert parsed_plain == {}

    parsed_env, err_env = _safe_parse_gateway_response({}, require_envelope=True)
    assert parsed_env is None
    _assert_standardized_malformed_error(err_env)

    unwrapped, err_ok = _safe_parse_gateway_response(
        {"jsonrpc": "2.0", "id": 1, "result": {"status": "ok"}},
        require_envelope=True,
    )
    assert err_ok is None
    assert unwrapped == {"status": "ok"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "raw_payload"),
    MALFORMED_CASES,
    ids=[case_id for case_id, _ in MALFORMED_CASES],
)
async def test_call_advanced_tool_call_path_handles_all_malformed_responses(
    monkeypatch: pytest.MonkeyPatch,
    case_id: str,
    raw_payload: Any,
) -> None:
    del case_id
    lite_mcp, source_mcp, gateway_fn = _make_gateway_pair()
    monkeypatch.setattr(
        source_mcp._tool_manager,
        "call_tool",
        AsyncMock(return_value=raw_payload),
    )

    direct = await gateway_fn(tool_name="sample_tool", arguments={"query": "x"})
    _assert_standardized_malformed_error(direct)

    async with Client(lite_mcp) as client:
        res = await client.call_tool(
            "call_advanced_tool",
            {"tool_name": "sample_tool", "arguments": {"query": "x"}},
        )
    assert res.is_error is False
    _assert_standardized_malformed_error(res.structured_content)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "raw_payload"),
    MALFORMED_CASES,
    ids=[case_id for case_id, _ in MALFORMED_CASES],
)
async def test_call_advanced_tool_list_path_handles_all_malformed_responses(
    monkeypatch: pytest.MonkeyPatch,
    case_id: str,
    raw_payload: Any,
) -> None:
    del case_id
    lite_mcp, source_mcp, gateway_fn = _make_gateway_pair()
    monkeypatch.setattr(
        source_mcp._tool_manager,
        "list_tools",
        MagicMock(return_value=raw_payload),
    )

    direct = await gateway_fn(tool_name="list")
    _assert_standardized_malformed_error(direct)

    async with Client(lite_mcp) as client:
        res = await client.call_tool("call_advanced_tool", {"tool_name": "list"})
    assert res.is_error is False
    _assert_standardized_malformed_error(res.structured_content)


@pytest.mark.asyncio
async def test_call_advanced_tool_list_path_rejects_unserializable_tool_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lite_mcp, source_mcp, _ = _make_gateway_pair()
    bad_tool = SimpleNamespace(
        name="broken_schema_tool",
        description="Broken",
        parameters={"default": float("nan")},
    )
    monkeypatch.setattr(source_mcp._tool_manager, "list_tools", MagicMock(return_value=[bad_tool]))

    async with Client(lite_mcp) as client:
        res = await client.call_tool("call_advanced_tool", {"tool_name": "list"})
    assert res.is_error is False
    _assert_standardized_malformed_error(res.structured_content)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "service_attr", "method_name", "call_args"),
    [
        ("map_site", "site_mapper", "map", {"seed_url": "https://example.com"}),
        (
            "extract_structured",
            "structured_extractor",
            "extract",
            {
                "schema_definition": {
                    "type": "object",
                    "properties": {"title": {"type": "string"}},
                },
                "urls": ["https://example.com"],
            },
        ),
        ("interact_page", "interactor", "interact", {"url": "https://example.com"}),
        ("close_interact_session", "interactor", "close", {"session_id": "sess-1"}),
    ],
)
@pytest.mark.parametrize(
    ("case_id", "raw_payload"),
    MALFORMED_CASES,
    ids=[case_id for case_id, _ in MALFORMED_CASES],
)
async def test_vnext_gateway_tools_handle_all_malformed_responses(
    tool_name: str,
    service_attr: str,
    method_name: str,
    call_args: dict[str, Any],
    case_id: str,
    raw_payload: Any,
) -> None:
    del case_id
    vnext_mcp, fake_runtime = _make_vnext_server()
    service = getattr(fake_runtime, service_attr)
    setattr(service, method_name, AsyncMock(return_value=raw_payload))

    async with Client(vnext_mcp) as client:
        res = await client.call_tool(tool_name, call_args)
    assert res.is_error is False
    _assert_standardized_malformed_error(res.structured_content)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "service_attr", "method_name", "call_args"),
    [
        ("map_site", "site_mapper", "map", {"seed_url": "https://example.com"}),
        (
            "extract_structured",
            "structured_extractor",
            "extract",
            {
                "schema_definition": {
                    "type": "object",
                    "properties": {"title": {"type": "string"}},
                },
                "urls": ["https://example.com"],
            },
        ),
        ("interact_page", "interactor", "interact", {"url": "https://example.com"}),
        ("close_interact_session", "interactor", "close", {"session_id": "sess-1"}),
    ],
)
async def test_vnext_gateway_tools_handle_json_decode_exception(
    tool_name: str,
    service_attr: str,
    method_name: str,
    call_args: dict[str, Any],
) -> None:
    vnext_mcp, fake_runtime = _make_vnext_server()
    service = getattr(fake_runtime, service_attr)
    setattr(
        service,
        method_name,
        AsyncMock(side_effect=json.JSONDecodeError("Expecting value", "{bad", 1)),
    )

    async with Client(vnext_mcp) as client:
        res = await client.call_tool(tool_name, call_args)
    assert res.is_error is False
    _assert_standardized_malformed_error(res.structured_content)


@pytest.mark.asyncio
async def test_vnext_tools_preserve_domain_errors() -> None:
    vnext_mcp, fake_runtime = _make_vnext_server()
    fake_runtime.site_mapper.map = AsyncMock(side_effect=UnsafeUrlError("blocked loopback url"))
    fake_runtime.structured_extractor.extract = AsyncMock(
        side_effect=LookupError("document not found")
    )

    async with Client(vnext_mcp) as client:
        unsafe_res = await client.call_tool("map_site", {"seed_url": "http://127.0.0.1"})
        missing_res = await client.call_tool(
            "extract_structured",
            {
                "schema_definition": {
                    "type": "object",
                    "properties": {"title": {"type": "string"}},
                },
                "urls": ["https://example.com"],
            },
        )
    assert unsafe_res.is_error is True
    assert missing_res.is_error is True
