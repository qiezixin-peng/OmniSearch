from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

if TYPE_CHECKING:
    from omnisearch.runtime import OmniRuntime

LITE_MCP_TOOLS: frozenset[str] = frozenset(
    {
        "search",
        "map_site",
        "fetch_page",
        "extract_structured",
        "interact_page",
        "search_documents",
        "research_start",
        "research_status",
        "research_get_result",
        "get_provider_diagnostics",
    }
)

_LITE_INSTRUCTIONS = (
    "Use search, map_site, fetch_page, extract_structured, interact_page "
    "(pass close_session=true on final step), search_documents, and research_* for core "
    "workflows. Use call_advanced_tool(tool_name='list') / call_advanced_tool(...) for all "
    "14 additional tools (crawl_site, merge_search_results, verify_claim, etc.) in-process."
)

_ADVANCED_TOOL_ALIASES: dict[str, str] = {
    "web_search": "search",
    "quick_search": "search",
    "batch_search": "search_batch",
    "batch_fetch": "fetch_batch",
}


def build_mcp_server(base_mcp: MCPServer, profile: str = "full") -> MCPServer:
    """Return the full 24-tool MCPServer or a 10-tool lite server with gateway access."""
    if profile == "full":
        return base_mcp
    if profile == "lite":
        profiled = MCPServer(
            "OmniSearch",
            description=base_mcp.description,
            version=base_mcp.version,
            instructions=_LITE_INSTRUCTIONS,
        )
        for tool in base_mcp._tool_manager.list_tools():
            if tool.name in LITE_MCP_TOOLS:
                profiled.add_tool(
                    tool.fn,
                    name=tool.name,
                    title=tool.title,
                    description=tool.description,
                    annotations=tool.annotations,
                    icons=tool.icons,
                    meta=tool.meta,
                )

        @profiled.tool(
            description=(
                "List or invoke any of the 14 advanced OmniSearch tools (e.g. crawl_site, "
                "merge_search_results, verify_claim, list_sources, get_document, search_batch, "
                "fetch_batch) in-process without restarting. Pass tool_name='list' for schemas."
            )
        )
        async def call_advanced_tool(
            tool_name: str,
            arguments: dict[str, Any] | None = None,
            ctx: Context | None = None,
        ) -> dict[str, Any]:
            normalized = tool_name.strip()
            if normalized == "list":
                requested = (arguments or {}).get("tool")
                requested_target = (
                    _ADVANCED_TOOL_ALIASES.get(requested.strip(), requested.strip())
                    if isinstance(requested, str) and requested.strip()
                    else requested
                )
                advanced = [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "input_schema": tool.parameters,
                    }
                    for tool in sorted(
                        base_mcp._tool_manager.list_tools(), key=lambda item: item.name
                    )
                    if tool.name not in LITE_MCP_TOOLS
                    and (not requested_target or tool.name == requested_target)
                ]
                return {"count": len(advanced), "advanced_tools": advanced}
            target = _ADVANCED_TOOL_ALIASES.get(normalized, normalized)
            if target == "call_advanced_tool" or base_mcp._tool_manager.get_tool(target) is None:
                raise ToolError(
                    f"unknown OmniSearch tool: {normalized!r}; "
                    "call with tool_name='list' to inspect available advanced tools"
                )
            result = await base_mcp._tool_manager.call_tool(
                target,
                arguments or {},
                context=ctx,
                convert_result=False,
            )
            return {"tool_name": target, "result": result}

        return profiled
    raise ValueError(f"unsupported MCP profile: {profile}")


async def mcp_maintenance_loop(
    get_runtime_if_initialized: Callable[[], OmniRuntime | None],
    interval_seconds: float = 21_600.0,
    initial_delay_seconds: float = 45.0,
) -> None:
    """Run periodic runtime cleanup without eager startup work."""
    await asyncio.sleep(initial_delay_seconds)
    while True:
        engine = get_runtime_if_initialized()
        if engine is not None and getattr(engine, "maintenance", None) is not None:
            with suppress(Exception):
                await asyncio.to_thread(
                    engine.maintenance.run_once,
                    active_profile_dirs=engine.active_chrome_profile_dirs(),
                )
        await asyncio.sleep(interval_seconds)
