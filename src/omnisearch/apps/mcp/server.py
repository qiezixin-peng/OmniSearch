from __future__ import annotations

import argparse
import asyncio
import logging
import os
from contextlib import suppress
from typing import TYPE_CHECKING, Any
from uuid import UUID

from mcp.server.mcpserver import Context, MCPServer

from omnisearch import __version__
from omnisearch.apps.mcp.planning_helpers import (
    AgentDiscoveryResult,
    AgentPlannedQuery,
    AgentSubQuestion,
    _build_agent_plan,
    _plan_channel_summary,
    _research_records_with_evidence,
    build_merged_results_payload,
    build_research_result_payload,
    build_research_status_payload,
    continue_research_task,
    fetch_urls_batch,
    list_sources_payload,
    run_search_batch,
    schedule_worker_task,
    start_research_task,
)
from omnisearch.apps.mcp.vnext_tools import register_vnext_tools
from omnisearch.core.evidence import EvidenceEvaluator, EvidenceItem
from omnisearch.domain.enums import Channel, ResearchStatus
from omnisearch.domain.models import SearchResult
from omnisearch.services.search import QuickSearchCommand

if TYPE_CHECKING:
    from omnisearch.runtime import OmniRuntime

__all__ = [
    "LITE_MCP_TOOLS",
    "AgentDiscoveryResult",
    "AgentPlannedQuery",
    "AgentSubQuestion",
    "_build_agent_plan",
    "_plan_channel_summary",
    "_research_records_with_evidence",
    "build_mcp_server",
    "mcp",
    "run",
    "runtime",
]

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

async def _aclose_runtime() -> None:
    global _runtime
    engine = _runtime
    _runtime = None
    pending = [task for task in list(_background_tasks) if not task.done()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    if engine is not None:
        await engine.aclose()


mcp = MCPServer(
    "OmniSearch",
    description="Agent-first multilingual, multi-source research and acquisition engine",
    version=__version__,
    instructions=(
        "Use search for a fast lookup. For complex questions, the calling Agent must decompose "
        "the problem, create multilingual queries, and call research_start. Research plans use "
        "both API providers and direct browser search by default. When the Agent runtime has its "
        "own web search or built-in browser, run those discovery paths alongside OmniSearch and "
        "use merge_search_results before synthesis. Poll research_status, retrieve "
        "research_get_result and get_evidence, then synthesize a cited answer with conflicts and "
        "unresolved gaps; never dump raw search results as the final answer."
    ),
)

_runtime: OmniRuntime | None = None
_background_tasks: set[asyncio.Task[Any]] = set()


def runtime() -> OmniRuntime:
    global _runtime
    if _runtime is None:
        from omnisearch.runtime import build_runtime

        _runtime = build_runtime()
    return _runtime


def _schedule_worker() -> None:
    schedule_worker_task(runtime(), _background_tasks)


@mcp.tool(description="Run a fast parallel search across selected real sources.")
async def search(
    query: str,
    sources: list[str] | None = None,
    language: str | None = None,
    max_results_per_source: int = 10,
) -> dict[str, Any]:
    response = await runtime().search.search(
        QuickSearchCommand(
            query=query,
            sources=sources or ["google", "duckduckgo", "github", "arxiv", "crossref", "openalex"],
            language=language,
            max_results_per_source=max_results_per_source,
        )
    )
    return response.model_dump(mode="json")


@mcp.tool(description="Run several independent queries concurrently across the search pool.")
async def search_batch(
    queries: list[str],
    sources: list[str] | None = None,
    language: str | None = None,
    max_results_per_source: int = 10,
) -> list[dict[str, Any]]:
    return await run_search_batch(
        runtime(),
        queries,
        sources=sources,
        language=language,
        max_results_per_source=max_results_per_source,
    )


@mcp.tool(description="Search an explicit subset of registered sources.")
async def search_sources(
    query: str,
    sources: list[str],
    language: str | None = None,
    max_results_per_source: int = 10,
) -> dict[str, Any]:
    if not sources:
        raise ValueError("at least one source is required")
    return await search(query, sources, language, max_results_per_source)


@mcp.tool(
    description=(
        "Merge flattened OmniSearch, Agent built-in web-search, and Agent built-in browser "
        "discoveries. Deduplicates by stable identifiers and canonical URL while preserving "
        "every discovery path and query."
    )
)
def merge_search_results(results: list[AgentDiscoveryResult]) -> dict[str, Any]:
    if not 1 <= len(results) <= 500:
        raise ValueError("results must contain between 1 and 500 items")
    records = [
        SearchResult(
            source_id=item.source_id,
            adapter_id=f"{item.discovery_path}_import",
            channel=Channel.BROWSER,
            result_type=item.result_type,
            title=item.title,
            url=item.url,
            original_language=item.language,
            snippet=item.snippet,
            external_identifiers=item.external_identifiers,
            raw_payload={
                "discovery_path": item.discovery_path,
                "query": item.query,
            },
        )
        for item in results
    ]
    return build_merged_results_payload(records)


@mcp.tool(
    description=(
        "Create a multilingual research task. When supplying custom queries, pass exact configured "
        "source IDs from omnisearch://sources/catalog (such as google, duckduckgo, github, arxiv), "
        "not generic labels like web or browser. The plan is forced to cover both real APIs and "
        "direct browser search; after completion the calling Agent must synthesize the evidence."
    )
)
async def research_start(
    question: str,
    original_language: str = "auto",
    max_rounds: int = 3,
    max_queries: int = 40,
    max_pages_to_fetch: int = 30,
    sub_questions: list[AgentSubQuestion] | None = None,
    queries: list[AgentPlannedQuery] | None = None,
) -> dict[str, Any]:
    return await start_research_task(
        runtime(),
        question=question,
        original_language=original_language,
        max_rounds=max_rounds,
        max_queries=max_queries,
        max_pages_to_fetch=max_pages_to_fetch,
        sub_questions=sub_questions,
        queries=queries,
        schedule_worker=_schedule_worker,
    )


@mcp.tool(description="Continue a partially completed persisted research task.")
async def research_continue(research_id: str) -> dict[str, Any]:
    return continue_research_task(runtime(), research_id, _schedule_worker)


@mcp.tool(description="Cancel a queued or running research task and stop new provider work.")
def research_cancel(research_id: str) -> dict[str, Any]:
    engine = runtime()
    identifier = UUID(research_id)
    task = engine.coordinator.change_status(identifier, ResearchStatus.CANCELLED)
    return {
        "research_id": research_id,
        "status": task.status.value,
        "cancelled_at": task.updated_at.isoformat(),
    }


@mcp.tool(description="Inspect persisted research state, coverage summary and events.")
async def research_status(research_id: str) -> dict[str, Any]:
    _schedule_worker()
    return build_research_status_payload(runtime(), research_id)


@mcp.tool(
    description=(
        "Retrieve persisted evidence for synthesis. The calling Agent must turn it into a direct "
        "cited answer, including conflicts and unresolved gaps."
    )
)
def research_get_result(research_id: str, limit: int = 100) -> dict[str, Any]:
    return build_research_result_payload(runtime(), research_id, limit)


@mcp.tool(description="Rate a research task's result sources from E1 to E5.")
def get_evidence(research_id: str, limit: int = 100) -> dict[str, Any]:
    engine = runtime()
    identifier = UUID(research_id)
    engine.coordinator.get(identifier)
    return {
        "research_id": research_id,
        "evidence": _research_records_with_evidence(engine, identifier, limit),
    }


@mcp.tool(description="Cross-check an explicit claim against Agent-selected evidence stances.")
def verify_claim(claim: str, evidence: list[EvidenceItem]) -> dict[str, Any]:
    return EvidenceEvaluator().verify_claim(claim, evidence).model_dump(mode="json")


@mcp.tool(description="Compute reproducible retrieval and citation quality metrics.")
def evaluate_search_quality(
    retrieved_keys: list[str],
    relevant_keys: list[str],
    source_ids: list[str] | None = None,
    languages: list[str] | None = None,
    primary_flags: list[bool] | None = None,
    citation_checks: list[bool] | None = None,
    k: int = 10,
) -> dict[str, Any]:
    from omnisearch.quality.metrics import evaluate_quality

    return evaluate_quality(
        retrieved_keys,
        set(relevant_keys),
        source_ids=source_ids,
        languages=languages,
        primary_flags=primary_flags,
        citation_checks=citation_checks,
        k=k,
    ).model_dump(mode="json")


@mcp.tool(description="Fetch, extract, version and chunk a public web page or PDF.")
async def fetch_page(
    url: str,
    use_browser_fallback: bool = True,
    solve_cloudflare: bool = True,
    respect_robots_txt: bool = True,
) -> dict[str, Any]:
    from omnisearch.services.acquisition import AcquisitionRequest

    engine = runtime()
    document = await engine.acquisition.fetch(
        AcquisitionRequest(
            url=url,
            use_browser_fallback=use_browser_fallback,
            solve_cloudflare=solve_cloudflare,
            respect_robots_txt=respect_robots_txt,
        )
    )
    stored = engine.documents.store(document)
    return {
        "document": document.model_dump(mode="json"),
        "stored": stored.model_dump(mode="json"),
    }


@mcp.tool(description="Fetch and persist several public pages or PDFs concurrently.")
async def fetch_batch(
    urls: list[str],
    use_browser_fallback: bool = True,
    solve_cloudflare: bool = True,
) -> list[dict[str, Any]]:
    return await fetch_urls_batch(
        runtime(),
        urls,
        use_browser_fallback=use_browser_fallback,
        solve_cloudflare=solve_cloudflare,
    )


@mcp.tool(
    description=(
        "Recursively fetch and persist a public site's pages with explicit page, depth and "
        "concurrency budgets. External domains are excluded by default."
    )
)
async def crawl_site(
    seed_url: str,
    max_pages: int = 20,
    max_depth: int = 2,
    concurrency: int = 4,
    same_host: bool = True,
    allowed_domains: list[str] | None = None,
    use_browser_fallback: bool = True,
    solve_cloudflare: bool = True,
) -> dict[str, Any]:
    from omnisearch.services.crawl import CrawlRequest

    report = await runtime().crawler.crawl(
        CrawlRequest(
            seed_url=seed_url,
            max_pages=max_pages,
            max_depth=max_depth,
            concurrency=concurrency,
            same_host=same_host,
            allowed_domains=allowed_domains or [],
            use_browser_fallback=use_browser_fallback,
            solve_cloudflare=solve_cloudflare,
        )
    )
    return report.model_dump(mode="json")


@mcp.tool(description="Read the latest persisted version and chunks of a document.")
def get_document(document_id: str) -> dict[str, Any]:
    return runtime().documents.get(UUID(document_id))


@mcp.tool(
    description=(
        "Search persisted full-text document chunks and return exact source passages, URLs and "
        "offsets. Optionally restrict results to one research task."
    )
)
def search_documents(
    query: str,
    research_id: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    identifier = UUID(research_id) if research_id else None
    return runtime().documents.search_chunks(query, research_id=identifier, limit=limit)


@mcp.tool(description="List search sources, adapter reliability classes and live availability.")
async def list_sources() -> list[dict[str, Any]]:
    return await list_sources_payload(runtime())


@mcp.tool(description="Report runtime configuration and health for active source adapters.")
async def get_source_health() -> list[dict[str, Any]]:
    return [item.model_dump(mode="json") for item in await runtime().search.health()]


@mcp.tool(
    description=(
        "Return durable cross-window provider reliability statistics and recent failures. "
        "Queries are represented only by SHA-256 hashes."
    )
)
def get_provider_diagnostics(hours: int = 24, limit: int = 100) -> dict[str, Any]:
    if not 1 <= hours <= 24 * 90:
        raise ValueError("hours must be between 1 and 2160")
    if not 1 <= limit <= 500:
        raise ValueError("limit must be between 1 and 500")
    engine = runtime()
    return {
        **engine.provider_telemetry.report(hours=hours, limit=limit),
        "runtime": engine.runtime_diagnostics(),
    }


register_vnext_tools(mcp, runtime)


def build_mcp_server(profile: str = "full") -> MCPServer:
    """Return the full 24-tool MCPServer or a 10-tool lite server with gateway access."""
    if profile == "full":
        return mcp
    if profile == "lite":
        profiled = MCPServer(
            "OmniSearch",
            description=mcp.description,
            version=mcp.version,
            instructions=_LITE_INSTRUCTIONS,
        )
        for tool in mcp._tool_manager.list_tools():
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
                advanced = [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "input_schema": tool.parameters,
                    }
                    for tool in sorted(
                        mcp._tool_manager.list_tools(), key=lambda item: item.name
                    )
                    if tool.name not in LITE_MCP_TOOLS
                    and (not requested or tool.name == requested)
                ]
                return {"count": len(advanced), "advanced_tools": advanced}
            if normalized == "call_advanced_tool" or mcp._tool_manager.get_tool(normalized) is None:
                raise ValueError(
                    f"unknown OmniSearch tool: {normalized!r}; "
                    "call with tool_name='list' to inspect available advanced tools"
                )
            result = await mcp._tool_manager.call_tool(
                normalized,
                arguments or {},
                context=ctx,
                convert_result=False,
            )
            return {"tool_name": normalized, "result": result}

        return profiled
    raise ValueError(f"unsupported MCP profile: {profile}")


async def _mcp_maintenance_loop(interval_seconds: float = 21_600.0) -> None:
    """Run periodic runtime cleanup in single-process HTTP mode without eager startup work."""
    while True:
        await asyncio.sleep(interval_seconds)
        engine = _runtime
        if engine is not None and getattr(engine, "maintenance", None) is not None:
            with suppress(Exception):
                await asyncio.to_thread(
                    engine.maintenance.run_once,
                    active_profile_dirs=engine.active_chrome_profile_dirs(),
                )


async def _serve_mcp(args: argparse.Namespace) -> None:
    profile = getattr(args, "profile", "full")
    active_mcp = build_mcp_server(profile)
    maintenance_task = (
        asyncio.create_task(_mcp_maintenance_loop()) if args.transport != "stdio" else None
    )
    try:
        if args.transport == "stdio":
            await active_mcp.run_stdio_async()
        else:
            # Stateless HTTP logs "Terminating session: None" at INFO on every call.
            logging.getLogger("mcp.server.streamable_http").setLevel(logging.WARNING)
            await active_mcp.run_streamable_http_async(
                host=args.host,
                port=args.port,
                stateless_http=True,
                json_response=True,
            )
    finally:
        if maintenance_task is not None:
            maintenance_task.cancel()
            with suppress(asyncio.CancelledError):
                await maintenance_task
        await _aclose_runtime()


def run() -> None:
    raw_profile = os.environ.get("OMNISEARCH_MCP_PROFILE", "full").strip().lower() or "full"
    default_profile = raw_profile if raw_profile in {"lite", "full"} else "full"
    parser = argparse.ArgumentParser()
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8010)
    parser.add_argument("--profile", choices=["lite", "full"], default=default_profile)
    args = parser.parse_args()
    asyncio.run(_serve_mcp(args))


if __name__ == "__main__":
    run()
