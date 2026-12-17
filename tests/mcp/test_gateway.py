import json
from typing import Any

import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from omnisearch.apps.mcp import server
from omnisearch.apps.mcp.vnext_tools import register_advanced_tool_gateway


def _assert_malformed_payload(payload: Any) -> None:
    assert isinstance(payload, dict)
    assert payload.get("error") == "malformed_response"
    details = payload.get("details")
    assert isinstance(details, str)
    assert details.strip()


def _make_isolated_gateway(
    tool_fn: Any, *, tool_name: str = "sample_tool"
) -> tuple[MCPServer, Any]:
    source = MCPServer("source-test")
    source.add_tool(tool_fn, name=tool_name)
    lite = MCPServer("lite-test")
    gateway_fn = register_advanced_tool_gateway(lite, source, frozenset())
    return lite, gateway_fn


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("merge_search_results", "{not valid json"),
        ("merge_search_results", "   "),
        ("list", "{bad json"),
    ],
)
async def test_gateway_returns_structured_error_on_malformed_json_input(
    tool_name: str,
    arguments: str,
) -> None:
    lite_server = server.build_mcp_server("lite")
    gateway_fn = lite_server._tool_manager.get_tool("call_advanced_tool").fn

    direct_payload = await gateway_fn(tool_name=tool_name, arguments=arguments)
    _assert_malformed_payload(direct_payload)

    async with Client(lite_server) as client:
        mcp_result = await client.call_tool(
            "call_advanced_tool",
            {"tool_name": tool_name, "arguments": arguments},
        )
    assert mcp_result.is_error is False
    _assert_malformed_payload(mcp_result.structured_content)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload",),
    [
        ({},),
        ({"tool_name": None},),
        ({"tool_name": "   "},),
        ({"tool_name": "merge_search_results", "arguments": {}},),
        ({"tool_name": "crawl_site", "arguments": {"max_pages": 5}},),
    ],
)
async def test_gateway_returns_structured_error_on_missing_fields(
    payload: dict[str, Any],
) -> None:
    lite_server = server.build_mcp_server("lite")
    gateway_fn = lite_server._tool_manager.get_tool("call_advanced_tool").fn

    direct_result = await gateway_fn(**payload)
    _assert_malformed_payload(direct_result)

    async with Client(lite_server) as client:
        mcp_result = await client.call_tool("call_advanced_tool", payload)
    assert mcp_result.is_error is False
    _assert_malformed_payload(mcp_result.structured_content)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        (123, {}),
        (["merge_search_results"], {}),
        ("merge_search_results", [1, 2, 3]),
        ("merge_search_results", "[1, 2, 3]"),
        ("merge_search_results", '"just-a-string"'),
        ("list", {"tool": 999}),
        ("merge_search_results", {"results": "not-a-list"}),
        ("crawl_site", {"seed_url": "https://example.com", "max_pages": True}),
    ],
)
async def test_gateway_returns_structured_error_on_type_errors(
    tool_name: Any,
    arguments: Any,
) -> None:
    lite_server = server.build_mcp_server("lite")
    gateway_fn = lite_server._tool_manager.get_tool("call_advanced_tool").fn

    direct_result = await gateway_fn(tool_name=tool_name, arguments=arguments)
    _assert_malformed_payload(direct_result)

    async with Client(lite_server) as client:
        mcp_result = await client.call_tool(
            "call_advanced_tool",
            {"tool_name": tool_name, "arguments": arguments},
        )
    assert mcp_result.is_error is False
    _assert_malformed_payload(mcp_result.structured_content)


@pytest.mark.asyncio
async def test_gateway_rejects_non_string_dict_keys_in_arguments() -> None:
    lite_server = server.build_mcp_server("lite")
    gateway_fn = lite_server._tool_manager.get_tool("call_advanced_tool").fn

    direct_result = await gateway_fn(tool_name="list", arguments={1: "crawl_site"})
    _assert_malformed_payload(direct_result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "downstream_output",
    [
        "{broken json",
        "   ",
        "123",
        '"plain string"',
        None,
        42,
        [123],
        {"score": float("nan")},
    ],
)
async def test_gateway_normalizes_malformed_downstream_responses(
    downstream_output: Any,
) -> None:
    def bad_downstream() -> Any:
        return downstream_output

    lite_server, gateway_fn = _make_isolated_gateway(bad_downstream)

    direct_result = await gateway_fn(tool_name="sample_tool", arguments={})
    _assert_malformed_payload(direct_result)

    async with Client(lite_server) as client:
        mcp_result = await client.call_tool(
            "call_advanced_tool", {"tool_name": "sample_tool", "arguments": {}}
        )
    assert mcp_result.is_error is False
    _assert_malformed_payload(mcp_result.structured_content)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: json.JSONDecodeError("Expecting value", "{bad", 1),
        lambda: KeyError("missing_key"),
        lambda: TypeError("unexpected type"),
        lambda: ValueError("malformed payload"),
    ],
)
async def test_gateway_normalizes_unhandled_downstream_data_exceptions(
    exc_factory: Any,
) -> None:
    def crashing_downstream() -> dict[str, Any]:
        raise exc_factory()

    lite_server, gateway_fn = _make_isolated_gateway(crashing_downstream)

    # Regression check: removing exception normalization causes UnexpectedToolError here.
    direct_result = await gateway_fn(tool_name="sample_tool", arguments={})
    _assert_malformed_payload(direct_result)

    async with Client(lite_server) as client:
        mcp_result = await client.call_tool(
            "call_advanced_tool", {"tool_name": "sample_tool", "arguments": {}}
        )
    assert mcp_result.is_error is False
    _assert_malformed_payload(mcp_result.structured_content)


@pytest.mark.asyncio
async def test_gateway_preserves_happy_path_and_unknown_tool_behavior() -> None:
    lite_server = server.build_mcp_server("lite")
    valid_merge_args = {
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
    }

    async with Client(lite_server) as client:
        listed = await client.call_tool("call_advanced_tool", {"tool_name": "list"})
        filtered = await client.call_tool(
            "call_advanced_tool",
            {"tool_name": "list", "arguments": {"tool": "crawl_site"}},
        )
        merged_dict = await client.call_tool(
            "call_advanced_tool",
            {"tool_name": "merge_search_results", "arguments": valid_merge_args},
        )
        merged_json = await client.call_tool(
            "call_advanced_tool",
            {
                "tool_name": "merge_search_results",
                "arguments": json.dumps(valid_merge_args),
            },
        )
        unknown = await client.call_tool(
            "call_advanced_tool", {"tool_name": "does_not_exist"}
        )
        recursive = await client.call_tool(
            "call_advanced_tool", {"tool_name": "call_advanced_tool"}
        )

    expected_advanced = {
        tool.name for tool in server.mcp._tool_manager.list_tools()
    } - set(server.LITE_MCP_TOOLS)

    assert listed.is_error is False
    assert listed.structured_content["count"] == len(expected_advanced)
    assert {
        item["name"] for item in listed.structured_content["advanced_tools"]
    } == expected_advanced
    assert filtered.is_error is False
    assert filtered.structured_content["count"] == 1

    assert merged_dict.is_error is False
    assert merged_dict.structured_content["tool_name"] == "merge_search_results"
    assert merged_dict.structured_content["result"]["unique_count"] == 1

    assert merged_json.is_error is False
    assert merged_json.structured_content["tool_name"] == "merge_search_results"
    assert merged_json.structured_content["result"]["unique_count"] == 1
    assert merged_json.structured_content["result"]["duplicates_removed"] == 1

    assert unknown.is_error is True
    assert recursive.is_error is True


@pytest.mark.asyncio
async def test_gateway_allows_valid_empty_containers_and_json_string_downstream_responses() -> None:
    def empty_dict_tool() -> dict[str, Any]:
        return {}

    def empty_list_tool() -> list[dict[str, Any]]:
        return []

    def json_object_tool() -> str:
        return json.dumps({"status": "ok", "items": [1, 2]})

    _, dict_gateway = _make_isolated_gateway(empty_dict_tool, tool_name="empty_dict_tool")
    _, empty_gateway = _make_isolated_gateway(empty_list_tool, tool_name="empty_list_tool")
    _, json_gateway = _make_isolated_gateway(json_object_tool, tool_name="json_object_tool")

    dict_res = await dict_gateway(tool_name="empty_dict_tool", arguments={})
    assert dict_res == {"tool_name": "empty_dict_tool", "result": {}}

    empty_res = await empty_gateway(tool_name="empty_list_tool", arguments={})
    assert empty_res == {"tool_name": "empty_list_tool", "result": []}

    json_res = await json_gateway(tool_name="json_object_tool", arguments={})
    assert json_res == {
        "tool_name": "json_object_tool",
        "result": {"status": "ok", "items": [1, 2]},
    }


@pytest.mark.asyncio
async def test_gateway_preserves_downstream_business_tool_error() -> None:
    def failing_business_tool() -> dict[str, Any]:
        raise ToolError("upstream rate limit exceeded")

    lite_server, gateway_fn = _make_isolated_gateway(
        failing_business_tool, tool_name="failing_business_tool"
    )

    with pytest.raises(ToolError, match="upstream rate limit exceeded"):
        await gateway_fn(tool_name="failing_business_tool", arguments={})

    async with Client(lite_server) as client:
        mcp_result = await client.call_tool(
            "call_advanced_tool",
            {"tool_name": "failing_business_tool", "arguments": {}},
        )
    assert mcp_result.is_error is True


@pytest.mark.asyncio
async def test_gateway_normalizes_nested_validation_tool_error() -> None:
    lite_server = server.build_mcp_server("lite")
    gateway_fn = lite_server._tool_manager.get_tool("call_advanced_tool").fn

    nested_invalid = {
        "tool_name": "merge_search_results",
        "arguments": {"results": [{"discovery_path": "invalid"}]},
    }
    direct_result = await gateway_fn(**nested_invalid)
    _assert_malformed_payload(direct_result)

    async with Client(lite_server) as client:
        mcp_result = await client.call_tool("call_advanced_tool", nested_invalid)
    assert mcp_result.is_error is False
    _assert_malformed_payload(mcp_result.structured_content)
