from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from uuid import UUID

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

if TYPE_CHECKING:
    from omnisearch.runtime import OmniRuntime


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
        from pydantic import ValidationError

        from omnisearch.security import UnsafeUrlError
        from omnisearch.services.interact import PageAction, PageInteractRequest

        try:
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
        except (ValidationError, ValueError, LookupError, UnsafeUrlError) as error:
            raise ToolError(f"{type(error).__name__}: {error}") from error
        return result.model_dump(mode="json")

    @mcp.tool(description="Close and release an active page interaction session.")
    async def close_interact_session(session_id: str) -> dict[str, Any]:
        closed = await get_runtime().interactor.close(session_id)
        return {"session_id": session_id, "closed": closed}
