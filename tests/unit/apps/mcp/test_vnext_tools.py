from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

from omnisearch.apps.mcp import vnext_tools
from omnisearch.apps.mcp.vnext_tools import register_advanced_tool_gateway


def _assert_malformed_error(payload: Any, *, expected_detail: str | None = None) -> None:
    assert isinstance(payload, dict)
    assert set(payload.keys()) == {"error", "details"}
    assert payload["error"] == vnext_tools._MALFORMED_RESPONSE_ERROR
    details = payload["details"]
    assert isinstance(details, str)
    assert details.strip()
    if expected_detail is not None:
        assert expected_detail in details


def _spy_malformed_error(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    recorded_details: list[str] = []
    original = vnext_tools._malformed_error

    def _wrapped(details: str) -> dict[str, Any]:
        recorded_details.append(details)
        return original(details)

    monkeypatch.setattr(vnext_tools, "_malformed_error", _wrapped)
    return recorded_details


def _build_gateway(
    tool_fn: Any | None = None,
    *,
    tool_name: str = "sample_tool",
) -> tuple[MCPServer, MCPServer, Any]:
    if tool_fn is None:

        def _default_tool(query: str = "ok") -> dict[str, Any]:
            return {"query": query}

        tool_fn = _default_tool

    source_mcp = MCPServer("source-unit-test")
    source_mcp.add_tool(tool_fn, name=tool_name)
    lite_mcp = MCPServer("lite-unit-test")
    gateway_fn = register_advanced_tool_gateway(lite_mcp, source_mcp, frozenset())
    return lite_mcp, source_mcp, gateway_fn


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_response", "expected_detail"),
    [
        ("", "empty string"),
        ("   \n\t ", "empty string"),
        ("{not-valid-json", "invalid JSON in downstream response"),
        ("null", "expected dict or list, got NoneType"),
        ("42", "expected dict or list, got int"),
        ('"plain-text"', "expected dict or list, got str"),
        (None, "expected dict or list, got NoneType"),
        (123, "expected dict or list, got int"),
        ({1: "non-string-key"}, "string keys"),
        (["not-a-dict"], "list item at index 0"),
        ([{"ok": True}, {2: "bad-key"}], "list item at index 1"),
        ({"metric": float("nan")}, "not valid strict JSON"),
        ({"metric": float("inf")}, "not valid strict JSON"),
        ({"unserializable": object()}, "not valid strict JSON"),
    ],
)
async def test_gateway_mocked_call_tool_malformed_responses_return_contract_error(
    monkeypatch: pytest.MonkeyPatch,
    raw_response: Any,
    expected_detail: str,
) -> None:
    lite_mcp, source_mcp, gateway_fn = _build_gateway()
    recorded_errors = _spy_malformed_error(monkeypatch)
    mock_call_tool = AsyncMock(return_value=raw_response)
    monkeypatch.setattr(source_mcp._tool_manager, "call_tool", mock_call_tool)

    direct_result = await gateway_fn(tool_name="sample_tool", arguments={"query": "test"})
    _assert_malformed_error(direct_result, expected_detail=expected_detail)
    assert len(recorded_errors) == 1
    assert expected_detail in recorded_errors[0]
    mock_call_tool.assert_awaited_once_with(
        "sample_tool",
        {"query": "test"},
        context=None,
        convert_result=False,
    )

    mock_call_tool.reset_mock()
    async with Client(lite_mcp) as client:
        mcp_result = await client.call_tool(
            "call_advanced_tool",
            {"tool_name": "sample_tool", "arguments": {"query": "test"}},
        )
    assert mcp_result.is_error is False
    _assert_malformed_error(mcp_result.structured_content, expected_detail=expected_detail)
    assert len(recorded_errors) == 2
    assert mock_call_tool.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_response", [{}, {"partial": 1}])
async def test_gateway_mocked_call_tool_empty_and_partial_dict_do_not_raise(
    monkeypatch: pytest.MonkeyPatch,
    raw_response: dict[str, Any],
) -> None:
    """Empty and partial dicts pass `_validate_downstream_response` without uncaught errors."""
    lite_mcp, source_mcp, gateway_fn = _build_gateway()
    recorded_errors = _spy_malformed_error(monkeypatch)
    mock_call_tool = AsyncMock(return_value=raw_response)
    monkeypatch.setattr(source_mcp._tool_manager, "call_tool", mock_call_tool)

    direct_result = await gateway_fn(tool_name="sample_tool", arguments={"query": "test"})
    assert direct_result == {"tool_name": "sample_tool", "result": raw_response}

    async with Client(lite_mcp) as client:
        mcp_result = await client.call_tool(
            "call_advanced_tool",
            {"tool_name": "sample_tool", "arguments": {"query": "test"}},
        )
    assert mcp_result.is_error is False
    assert mcp_result.structured_content == {"tool_name": "sample_tool", "result": raw_response}
    assert recorded_errors == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: json.JSONDecodeError("Expecting value", "{bad", 1),
        lambda: TypeError("unexpected payload type"),
        lambda: ValueError("malformed payload value"),
        lambda: KeyError("missing_field"),
        lambda: AttributeError("missing_attr"),
    ],
)
async def test_gateway_mocked_call_tool_data_exceptions_return_malformed_error(
    monkeypatch: pytest.MonkeyPatch,
    exc_factory: Any,
) -> None:
    lite_mcp, source_mcp, gateway_fn = _build_gateway()
    recorded_errors = _spy_malformed_error(monkeypatch)
    mock_call_tool = AsyncMock(side_effect=exc_factory())
    monkeypatch.setattr(source_mcp._tool_manager, "call_tool", mock_call_tool)

    direct_result = await gateway_fn(tool_name="sample_tool", arguments={})
    _assert_malformed_error(direct_result, expected_detail="produced malformed data")

    async with Client(lite_mcp) as client:
        mcp_result = await client.call_tool(
            "call_advanced_tool",
            {"tool_name": "sample_tool", "arguments": {}},
        )
    assert mcp_result.is_error is False
    _assert_malformed_error(
        mcp_result.structured_content,
        expected_detail="produced malformed data",
    )
    assert len(recorded_errors) == 2


@pytest.mark.asyncio
async def test_gateway_mocked_wrapped_data_exceptions_return_malformed_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lite_mcp, source_mcp, gateway_fn = _build_gateway()
    recorded_errors = _spy_malformed_error(monkeypatch)

    tool_err_with_data_cause = ToolError("validation failed")
    tool_err_with_data_cause.__cause__ = ValueError("missing required key")
    monkeypatch.setattr(
        source_mcp._tool_manager,
        "call_tool",
        AsyncMock(side_effect=tool_err_with_data_cause),
    )
    tool_err_result = await gateway_fn(tool_name="sample_tool", arguments={})
    _assert_malformed_error(tool_err_result, expected_detail="invalid arguments for 'sample_tool'")

    unexpected_with_data_cause = UnexpectedToolError("downstream parse error")
    unexpected_with_data_cause.__cause__ = KeyError("items")
    monkeypatch.setattr(
        source_mcp._tool_manager,
        "call_tool",
        AsyncMock(side_effect=unexpected_with_data_cause),
    )
    unexpected_result = await gateway_fn(tool_name="sample_tool", arguments={})
    _assert_malformed_error(
        unexpected_result,
        expected_detail="invalid arguments for 'sample_tool': 'items'",
    )
    assert len(recorded_errors) == 2
