from __future__ import annotations

import asyncio
import os
import socket
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from pydantic import Field, HttpUrl

from omnisearch.core.evidence import EvidenceEvaluator, EvidenceItem
from omnisearch.domain.enums import SourceCategory
from omnisearch.domain.models import ResearchBudget, ResearchCreate, SearchResult, StrictModel
from omnisearch.providers.aliases import normalize_source_ids

if TYPE_CHECKING:
    from omnisearch.core.planning import ResearchPlan
    from omnisearch.runtime import OmniRuntime


class AgentSubQuestion(StrictModel):
    key: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$")
    objective: str = Field(min_length=3, max_length=1000)
    categories: set[SourceCategory] = Field(default_factory=lambda: {SourceCategory.WEB})
    evidence_requirements: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)


class AgentPlannedQuery(StrictModel):
    sub_question_key: str
    language: str = Field(min_length=2, max_length=35)
    query: str = Field(min_length=1, max_length=2000)
    sources: list[str] = Field(min_length=1)
    purpose: str = Field(default="agent-supplied research query", max_length=1000)


class AgentDiscoveryResult(StrictModel):
    """One flattened discovery from OmniSearch or the calling Agent's search/browser paths."""

    discovery_path: str = Field(pattern=r"^(omnisearch|agent_builtin|agent_browser)$")
    source_id: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=2000)
    url: HttpUrl
    query: str | None = Field(default=None, max_length=2000)
    snippet: str | None = None
    result_type: str = Field(default="web", min_length=1, max_length=80)
    language: str | None = Field(default=None, max_length=35)
    external_identifiers: dict[str, str] = Field(default_factory=dict)


def _build_agent_plan(
    engine: OmniRuntime,
    question: str,
    original_language: str,
    budget: ResearchBudget,
    sub_questions: list[AgentSubQuestion],
    queries: list[AgentPlannedQuery],
) -> ResearchPlan:
    from omnisearch.core.planning import PlannedQuery, PlannedSubQuestion, ResearchPlan

    if not sub_questions or not queries:
        raise ValueError("agent-supplied planning requires both sub_questions and queries")
    if len(sub_questions) > budget.max_sub_questions:
        raise ValueError("agent plan exceeds max_sub_questions")
    if len(queries) > budget.max_queries:
        raise ValueError("agent plan exceeds max_queries")
    keys = [item.key for item in sub_questions]
    if len(keys) != len(set(keys)):
        raise ValueError("agent sub-question keys must be unique")
    key_ids = {key: uuid4() for key in keys}
    known = set(key_ids)
    for item in sub_questions:
        unknown = set(item.depends_on) - known
        if unknown:
            raise ValueError(f"unknown sub-question dependencies: {sorted(unknown)}")
        if item.key in item.depends_on:
            raise ValueError(f"sub-question cannot depend on itself: {item.key}")
    query_keys = {item.sub_question_key for item in queries}
    unknown_query_keys = query_keys - known
    if unknown_query_keys:
        raise ValueError(f"queries reference unknown sub-questions: {sorted(unknown_query_keys)}")
    missing_queries = known - query_keys
    if missing_queries:
        raise ValueError(f"sub-questions without queries: {sorted(missing_queries)}")
    normalized_per_query = [normalize_source_ids(query.sources) for query in queries]
    requested_sources = {source for sources in normalized_per_query for source in sources}
    valid_sources = sorted(engine.search.configured_sources)
    unknown_sources = requested_sources - engine.search.available_sources
    if unknown_sources:
        raise ValueError(
            f"unknown search sources: {sorted(unknown_sources)}; "
            f"valid configured sources: {valid_sources}"
        )
    unconfigured_sources = requested_sources - engine.search.configured_sources
    if unconfigured_sources:
        raise ValueError(
            f"search sources are not configured: {sorted(unconfigured_sources)}; "
            f"valid configured sources: {valid_sources}"
        )
    language = (
        original_language
        if original_language != "auto"
        else engine.research.planner.analyzer.detect_language(question)
    )
    plan = ResearchPlan(
        question=question,
        original_language=language,
        budget=budget,
        sub_questions=[
            PlannedSubQuestion(
                id=key_ids[item.key],
                objective=item.objective,
                categories=item.categories,
                evidence_requirements=item.evidence_requirements,
                depends_on=[key_ids[key] for key in item.depends_on],
            )
            for item in sub_questions
        ],
        queries=[
            PlannedQuery(
                sub_question_id=key_ids[item.sub_question_key],
                language=item.language,
                query=item.query,
                sources=sources,
                purpose=item.purpose,
            )
            for item, sources in zip(queries, normalized_per_query, strict=True)
        ],
    )
    return engine.research.planner.ensure_dual_channel(plan)


def _plan_channel_summary(engine: OmniRuntime, plan: ResearchPlan) -> dict[str, list[str]]:
    summary: dict[str, list[str]] = {"api": [], "browser": []}
    for source in dict.fromkeys(
        source for query in plan.queries for source in query.sources
    ):
        channel = engine.search.source_channels.get(source)
        if channel is not None:
            summary[channel.value].append(source)
    return summary


def schedule_worker_task(engine: OmniRuntime, background_tasks: set[asyncio.Task[Any]]) -> None:
    from omnisearch.workers.research_worker import ResearchWorker

    worker = ResearchWorker(
        f"{socket.gethostname()}-{os.getpid()}",
        engine.jobs,
        engine.research,
        engine.repository,
    )
    background = asyncio.create_task(worker.run_once())
    background_tasks.add(background)
    background.add_done_callback(background_tasks.discard)


def _research_records_with_evidence(
    engine: OmniRuntime, research_id: UUID, limit: int
) -> list[dict[str, Any]]:
    evaluator = EvidenceEvaluator()
    documents = engine.documents.evidence_for_research(research_id)
    enriched: list[dict[str, Any]] = []
    for record in engine.repository.result_records(research_id, limit):
        document = documents.get(record["result_id"])
        assessment = evaluator.evaluate(
            EvidenceItem(
                source_id=record["source_id"],
                result_type=record["result_type"],
                url=record["url"],
                content_length=document["content_length"] if document else 0,
            )
        )
        enriched.append(
            {
                **record,
                "document": document,
                "evidence_assessment": assessment.model_dump(mode="json"),
            }
        )
    return enriched


def build_research_result_payload(
    engine: OmniRuntime, research_id: str, limit: int
) -> dict[str, Any]:
    identifier = UUID(research_id)
    task = engine.coordinator.get(identifier)
    merged_event = next(
        (
            event
            for event in reversed(engine.coordinator.events(identifier))
            if event.event_type == "RESULTS_MERGED"
        ),
        None,
    )
    return {
        "research_id": research_id,
        "status": task.status.value,
        "summary": engine.repository.search_summary(identifier),
        "query_progress": engine.repository.query_progress(identifier),
        "coverage_matrix": engine.repository.coverage_matrix(identifier),
        "quality": (
            {
                "gate_passed": merged_event.payload.get("quality_gate_passed"),
                "issues": merged_event.payload.get("quality_issues", []),
            }
            if merged_event
            else None
        ),
        "retrieval_failures": (
            merged_event.payload.get("source_failure_breakdown", []) if merged_event else []
        ),
        "acquisition_failures": (
            merged_event.payload.get("acquisition_failure_details", []) if merged_event else []
        ),
        "results": _research_records_with_evidence(engine, identifier, limit),
        "agent_next_action": (
            "Synthesize a direct answer for the user from these records; cite supporting sources, "
            "state material conflicts, and identify unresolved gaps."
        ),
    }


async def fetch_urls_batch(
    engine: OmniRuntime,
    urls: list[str],
    *,
    use_browser_fallback: bool,
    solve_cloudflare: bool,
    use_keenable_fallback: bool = True,
) -> list[dict[str, Any]]:
    from omnisearch.services.acquisition import AcquisitionRequest

    if not 1 <= len(urls) <= 50:
        raise ValueError("urls must contain between 1 and 50 items")
    commands = [
        AcquisitionRequest(
            url=url,
            use_browser_fallback=use_browser_fallback,
            use_keenable_fallback=use_keenable_fallback,
            solve_cloudflare=solve_cloudflare,
        )
        for url in urls
    ]
    batch_results = await engine.acquisition.fetch_batch(commands)
    output: list[dict[str, Any]] = []
    for url, (document, error) in zip(urls, batch_results, strict=True):
        if error is not None or document is None:
            output.append(
                {
                    "url": url,
                    "error": (
                        f"{type(error).__name__}: {error}"
                        if error is not None
                        else "AcquisitionError: no document returned"
                    ),
                }
            )
            continue
        try:
            stored = engine.documents.store(document)
            output.append(
                {
                    "url": url,
                    "document": document.model_dump(mode="json"),
                    "stored": stored.model_dump(mode="json"),
                }
            )
        except Exception as store_error:
            output.append(
                {"url": url, "error": f"{type(store_error).__name__}: {store_error}"}
            )
    return output


async def list_sources_payload(engine: OmniRuntime) -> list[dict[str, Any]]:
    health = await engine.search.health()
    health_by_source = {item.source_id: item for item in health}
    records: list[dict[str, Any]] = []
    for source in engine.sources.list():
        record = source.model_dump(mode="json")
        live = health_by_source.get(source.source_id)
        record["runtime"] = (
            live.model_dump(mode="json")
            if live is not None
            else {
                "source_id": source.source_id,
                "configured": False,
                "healthy": False,
                "status": "not_registered",
            }
        )
        record["auto_selectable"] = bool(
            live is not None and live.configured and live.healthy
        )
        records.append(record)
    return records


async def run_search_batch(
    engine: OmniRuntime,
    queries: list[str],
    *,
    sources: list[str] | None,
    language: str | None,
    max_results_per_source: int,
) -> list[dict[str, Any]]:
    from omnisearch.services.search import QuickSearchCommand
    from omnisearch.services.search_models import select_default_sources

    if not 1 <= len(queries) <= 50:
        raise ValueError("queries must contain between 1 and 50 items")
    configured = engine.search.configured_sources if sources is None else None
    semaphore = asyncio.Semaphore(6)

    async def run_query(query: str) -> dict[str, Any]:
        async with semaphore:
            selected = select_default_sources(query, configured) if sources is None else sources
            response = await engine.search.search(
                QuickSearchCommand(
                    query=query, sources=selected, language=language,
                    max_results_per_source=max_results_per_source,
                )
            )
            return response.model_dump(mode="json")

    return await asyncio.gather(*(run_query(query) for query in queries))


def build_research_status_payload(engine: OmniRuntime, research_id: str) -> dict[str, Any]:
    identifier = UUID(research_id)
    task = engine.coordinator.get(identifier)
    return {
        "task": task.model_dump(mode="json"),
        "search_summary": engine.repository.search_summary(identifier),
        "query_progress": engine.repository.query_progress(identifier),
        "coverage_matrix": engine.repository.coverage_matrix(identifier),
        "events": [
            event.model_dump(mode="json") for event in engine.coordinator.events(identifier)
        ],
    }


def build_merged_results_payload(records: list[SearchResult]) -> dict[str, Any]:
    from omnisearch.services.search import MultiSourceSearchService

    merged = MultiSourceSearchService.merge_records(records)
    return {
        "input_count": len(records),
        "unique_count": len(merged),
        "duplicates_removed": len(records) - len(merged),
        "results": [
            {
                "canonical_key": item.canonical_key,
                "primary": item.primary.model_dump(mode="json"),
                "occurrences": [record.model_dump(mode="json") for record in item.occurrences],
                "discovery_paths": list(
                    dict.fromkeys(
                        str(record.raw_payload.get("discovery_path", "unknown"))
                        for record in item.occurrences
                    )
                ),
                "queries": list(
                    dict.fromkeys(
                        str(record.raw_payload["query"])
                        for record in item.occurrences
                        if record.raw_payload.get("query")
                    )
                ),
            }
            for item in merged
        ],
        "agent_next_action": (
            "Review only high-confidence semantic/title near-duplicates that remain, then "
            "synthesize the answer without counting repeated discovery of one document as "
            "independent evidence."
        ),
    }


async def start_research_task(
    engine: OmniRuntime,
    *,
    question: str,
    original_language: str,
    max_rounds: int,
    max_queries: int,
    max_pages_to_fetch: int,
    sub_questions: list[AgentSubQuestion] | None,
    queries: list[AgentPlannedQuery] | None,
    schedule_worker: Any,
) -> dict[str, Any]:
    if (sub_questions is None) != (queries is None):
        raise ValueError("provide both sub_questions and queries, or neither")
    budget = ResearchBudget(
        max_rounds=max_rounds, max_queries=max_queries, max_pages_to_fetch=max_pages_to_fetch
    )
    if sub_questions is not None and queries is not None:
        plan = _build_agent_plan(
            engine, question, original_language, budget, sub_questions, queries
        )
        planning_mode = "agent_supplied"
    else:
        plan = await engine.research.planner.plan_async(question, budget)
        planning_mode = "heuristic_fallback"
    task = engine.coordinator.create(
        ResearchCreate(question=question, original_language=original_language, budget=budget)
    )
    engine.repository.apply_plan(task.id, plan)
    job_id = engine.jobs.enqueue(
        "research.execute",
        {"research_id": str(task.id)},
        idempotency_key=f"research.execute:{task.id}",
    )
    schedule_worker()
    return {
        "research_id": str(task.id),
        "job_id": str(job_id),
        "status": "scheduled",
        "planning_mode": planning_mode,
        "sub_questions_count": len(plan.sub_questions),
        "queries_count": len(plan.queries),
        "channel_strategy": "required_dual_channel",
        "channel_sources": _plan_channel_summary(engine, plan),
        "agent_next_action": (
            "Poll research_status until completed/partial, retrieve research_get_result and "
            "get_evidence, then answer the user with cited synthesis, conflicts and open gaps."
        ),
    }


def continue_research_task(
    engine: OmniRuntime, research_id: str, schedule_worker: Any
) -> dict[str, Any]:
    identifier = UUID(research_id)
    task = engine.coordinator.get(identifier)
    if task.status.value != "partial":
        raise ValueError("only a partial research task can be continued")
    event_count = len(engine.coordinator.events(identifier))
    job_id = engine.jobs.enqueue(
        "research.execute",
        {"research_id": research_id},
        idempotency_key=f"research.continue:{research_id}:{event_count}",
    )
    schedule_worker()
    return {"research_id": research_id, "job_id": str(job_id), "status": "scheduled"}
