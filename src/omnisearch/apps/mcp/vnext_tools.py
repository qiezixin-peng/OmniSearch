from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any
from uuid import UUID

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

if TYPE_CHECKING:
    from omnisearch.runtime import OmniRuntime

_MALFORMED_RESPONSE_ERROR = "malformed_response"
_DATA_EXCEPTION_TYPES = (
    json.JSONDecodeError,
    TypeError,
    ValueError,
    KeyError,
    AttributeError,
)


def _malformed_error(details: str) -> dict[str, Any]:
    """Build a normalized structured error payload for malformed gateway inputs or outputs."""
    return {"error": _MALFORMED_RESPONSE_ERROR, "details": details}


def _matches_schema_type(
    value: Any,
    schema: dict[str, Any],
    defs: dict[str, Any] | None = None,
) -> bool:
    """Validate basic JSON Schema types using only the Python standard library."""
    if "$ref" in schema:
        ref = schema["$ref"]
        if isinstance(ref, str) and ref.startswith("#/$defs/") and defs:
            target = defs.get(ref.removeprefix("#/$defs/"))
            if isinstance(target, dict):
                return _matches_schema_type(value, target, defs)
        return True

    if "anyOf" in schema:
        branches = schema["anyOf"]
        if isinstance(branches, list):
            return any(
                isinstance(branch, dict) and _matches_schema_type(value, branch, defs)
                for branch in branches
            )

    expected_type = schema.get("type")
    if expected_type is None:
        return True
    if expected_type == "null":
        return value is None
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "array":
        if not isinstance(value, list):
            return False
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            return all(_matches_schema_type(item, item_schema, defs) for item in value)
        return True
    if expected_type == "object":
        if not isinstance(value, dict) or any(not isinstance(k, str) for k in value):
            return False
        required_keys = schema.get("required")
        if isinstance(required_keys, list) and any(key not in value for key in required_keys):
            return False
        properties = schema.get("properties")
        if isinstance(properties, dict):
            for key, prop_schema in properties.items():
                if (
                    key in value
                    and isinstance(prop_schema, dict)
                    and not _matches_schema_type(value[key], prop_schema, defs)
                ):
                    return False
        return True
    return True


def _parse_gateway_arguments(arguments: Any) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Parse and validate raw gateway `arguments` into a string-keyed dictionary."""
    if arguments is None:
        return {}, None
    if isinstance(arguments, str):
        if not arguments.strip():
            return None, _malformed_error("invalid JSON in arguments: empty string")
        try:
            decoded = json.loads(arguments)
        except json.JSONDecodeError as exc:
            return None, _malformed_error(
                f"invalid JSON in arguments: {exc.msg} (line {exc.lineno}, col {exc.colno})"
            )
        if not isinstance(decoded, dict):
            return None, _malformed_error(
                f"invalid arguments type: expected JSON object, got {type(decoded).__name__}"
            )
        arguments = decoded

    if not isinstance(arguments, dict):
        return None, _malformed_error(
            f"invalid arguments type: expected dict, JSON string, or None, "
            f"got {type(arguments).__name__}"
        )
    if any(not isinstance(key, str) for key in arguments):
        return None, _malformed_error("invalid arguments keys: expected string keys")
    return arguments, None


def _validate_tool_arguments(
    tool_name: str,
    arguments: dict[str, Any],
    input_schema: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Check required fields and parameter types against the target tool's JSON Schema."""
    if not isinstance(input_schema, dict):
        return None
    defs = input_schema.get("$defs")
    defs_dict = defs if isinstance(defs, dict) else None

    required = input_schema.get("required")
    if isinstance(required, list):
        missing = [field for field in required if field not in arguments]
        if missing:
            joined = ", ".join(missing)
            return _malformed_error(
                f"missing required argument(s) for {tool_name!r}: {joined}"
            )

    properties = input_schema.get("properties")
    if isinstance(properties, dict):
        for field, value in arguments.items():
            prop_schema = properties.get(field)
            if isinstance(prop_schema, dict) and not _matches_schema_type(
                value, prop_schema, defs_dict
            ):
                return _malformed_error(
                    f"invalid type for argument {field!r} on {tool_name!r}: "
                    f"got {type(value).__name__}"
                )
    return None


def _validate_downstream_response(raw_result: Any) -> tuple[Any, dict[str, Any] | None]:
    """Normalize and validate downstream tool output as strict JSON-compatible data."""
    candidate = raw_result
    if isinstance(candidate, str):
        if not candidate.strip():
            return None, _malformed_error("downstream response is an empty string")
        try:
            candidate = json.loads(candidate)
        except json.JSONDecodeError as exc:
            return None, _malformed_error(
                f"invalid JSON in downstream response: {exc.msg} "
                f"(line {exc.lineno}, col {exc.colno})"
            )

    if isinstance(candidate, dict):
        if any(not isinstance(key, str) for key in candidate):
            return None, _malformed_error("downstream response object must have string keys")
    elif isinstance(candidate, list):
        for index, item in enumerate(candidate):
            if not isinstance(item, dict) or any(not isinstance(key, str) for key in item):
                return None, _malformed_error(
                    f"downstream response list item at index {index} must be a string-keyed object"
                )
    else:
        return None, _malformed_error(
            f"invalid downstream response type: expected dict or list, "
            f"got {type(candidate).__name__}"
        )

    try:
        json.dumps(candidate, allow_nan=False)
    except (TypeError, ValueError) as exc:
        return None, _malformed_error(f"downstream response is not valid strict JSON: {exc}")

    return candidate, None


def register_advanced_tool_gateway(
    profiled: MCPServer,
    source_mcp: MCPServer,
    lite_tools: frozenset[str],
) -> Callable[..., Awaitable[dict[str, Any]]]:
    """Register the `call_advanced_tool` gateway on the lite MCP server."""

    @profiled.tool(
        description=(
            "List or invoke any of the 14 advanced OmniSearch tools (e.g. crawl_site, "
            "merge_search_results, verify_claim, list_sources, get_document, search_batch, "
            "fetch_batch) in-process without restarting. Pass tool_name='list' for schemas."
        )
    )
    async def call_advanced_tool(
        tool_name: Any = None,
        arguments: Any = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        if tool_name is None:
            return _malformed_error("missing required field: tool_name")
        if not isinstance(tool_name, str):
            return _malformed_error(
                f"invalid type for tool_name: expected str, got {type(tool_name).__name__}"
            )
        normalized = tool_name.strip()
        if not normalized:
            return _malformed_error("missing required field: tool_name")

        parsed_arguments, arg_error = _parse_gateway_arguments(arguments)
        if arg_error is not None:
            return arg_error
        assert parsed_arguments is not None

        if normalized == "list":
            requested = parsed_arguments.get("tool")
            if requested is not None and not isinstance(requested, str):
                return _malformed_error(
                    f"invalid type for arguments.tool: expected str or None, "
                    f"got {type(requested).__name__}"
                )
            advanced = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.parameters,
                }
                for tool in sorted(
                    source_mcp._tool_manager.list_tools(), key=lambda item: item.name
                )
                if tool.name not in lite_tools and (not requested or tool.name == requested)
            ]
            return {"count": len(advanced), "advanced_tools": advanced}

        target_tool = (
            None
            if normalized == "call_advanced_tool"
            else source_mcp._tool_manager.get_tool(normalized)
        )
        if target_tool is None:
            raise ValueError(
                f"unknown OmniSearch tool: {normalized!r}; "
                "call with tool_name='list' to inspect available advanced tools"
            )

        schema_error = _validate_tool_arguments(
            normalized, parsed_arguments, getattr(target_tool, "parameters", None)
        )
        if schema_error is not None:
            return schema_error

        try:
            raw_result = await source_mcp._tool_manager.call_tool(
                normalized,
                parsed_arguments,
                context=ctx,
                convert_result=False,
            )
        except ToolError as exc:
            if isinstance(exc.__cause__, _DATA_EXCEPTION_TYPES):
                return _malformed_error(
                    f"invalid arguments for {normalized!r}: {exc.__cause__}"
                )
            raise
        except UnexpectedToolError as exc:
            cause = exc.__cause__
            if isinstance(cause, _DATA_EXCEPTION_TYPES):
                return _malformed_error(
                    f"downstream tool {normalized!r} produced malformed data: {cause}"
                )
            raise
        except _DATA_EXCEPTION_TYPES as exc:
            return _malformed_error(
                f"downstream tool {normalized!r} produced malformed data: {exc}"
            )

        validated_result, response_error = _validate_downstream_response(raw_result)
        if response_error is not None:
            return response_error
        return {"tool_name": normalized, "result": validated_result}

    return call_advanced_tool


def register_vnext_tools(mcp: MCPServer, get_runtime: Callable[[], OmniRuntime]) -> None:
    """Register vNext discovery, structured extraction, and interaction tools lazily."""

    @mcp.tool(
        description=(
            "Discover and optionally rank public URLs on a website using robots.txt, "
            "XML sitemaps, and landing-page links before selective fetching."
        )
    )
    async def map_site(
        seed_url: str,
        search: str | None = None,
        max_urls: int = 200,
        include_subdomains: bool = False,
        use_sitemap: bool = True,
        use_page_links: bool = True,
        respect_robots_txt: bool = True,
    ) -> dict[str, Any]:
        from omnisearch.services.site_map import SiteMapRequest

        report = await get_runtime().site_mapper.map(
            SiteMapRequest(
                seed_url=seed_url,
                search=search,
                max_urls=max_urls,
                include_subdomains=include_subdomains,
                use_sitemap=use_sitemap,
                use_page_links=use_page_links,
                respect_robots_txt=respect_robots_txt,
            )
        )
        return report.model_dump(mode="json")

    @mcp.tool(
        description=(
            "Extract schema-constrained structured JSON from persisted documents, research tasks, "
            "or public URLs with exact chunk offsets and E1-E5 evidence provenance."
        )
    )
    async def extract_structured(
        schema_definition: dict[str, Any],
        prompt: str = "",
        urls: list[str] | None = None,
        document_ids: list[str] | None = None,
        research_id: str | None = None,
        use_model: bool = True,
        strict_validation: bool = False,
    ) -> dict[str, Any]:
        from omnisearch.services.structured_extract import StructuredExtractRequest

        parsed_doc_ids = [UUID(item) for item in (document_ids or [])]
        parsed_research_id = UUID(research_id) if research_id else None
        result = await get_runtime().structured_extractor.extract(
            StructuredExtractRequest(
                schema_definition=schema_definition,
                prompt=prompt,
                urls=urls or [],
                document_ids=parsed_doc_ids,
                research_id=parsed_research_id,
                use_model=use_model,
                strict_validation=strict_validation,
            )
        )
        return result.model_dump(mode="json")

    @mcp.tool(
        description=(
            "Run controlled declarative actions (click, fill, press, scroll, wait_selector, "
            "evaluate_text) in an isolated page session and extract the updated content."
        )
    )
    async def interact_page(
        url: str | None = None,
        session_id: str | None = None,
        backend: str = "auto",
        actions: list[dict[str, Any]] | None = None,
        keep_session: bool = True,
        close_session: bool = False,
        handoff_to_user: bool = False,
        store_document: bool = True,
        timeout_ms: int = 30_000,
    ) -> dict[str, Any]:
        from omnisearch.services.interact import PageAction, PageInteractRequest

        parsed_actions = [PageAction.model_validate(item) for item in (actions or [])]
        result = await get_runtime().interactor.interact(
            PageInteractRequest(
                url=url,
                session_id=session_id,
                backend=backend,
                actions=parsed_actions,
                keep_session=keep_session,
                close_session=close_session,
                handoff_to_user=handoff_to_user,
                store_document=store_document,
                timeout_ms=timeout_ms,
            )
        )
        return result.model_dump(mode="json")

    @mcp.tool(description="Close and release an active page interaction session.")
    async def close_interact_session(session_id: str) -> dict[str, Any]:
        closed = await get_runtime().interactor.close(session_id)
        return {"session_id": session_id, "closed": closed}
