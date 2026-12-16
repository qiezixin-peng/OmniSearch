from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.orm import selectinload

from omnisearch.core.planning import PlannedQuery, PlannedSubQuestion, ResearchPlan
from omnisearch.domain.enums import ResearchStatus
from omnisearch.domain.models import ResearchBudget, ResearchEvent, ResearchTask, SubQuestion
from omnisearch.services.search import QuickSearchResponse
from omnisearch.storage.database import Database
from omnisearch.storage.repository_ranking import (
    ResearchRankingMixin,
    compact_occurrence,
    merge_compacted_raw_payload,
    select_richer_result_type,
)
from omnisearch.storage.tables import (
    QueryResultDiscoveryRow,
    QueryVariantRow,
    QuestionDependencyRow,
    ResearchEventRow,
    ResearchTaskRow,
    SearchResultRow,
    SubQuestionRow,
)


class ResearchNotFound(LookupError):
    pass


class SqlResearchRepository(ResearchRankingMixin):
    def __init__(self, database: Database) -> None:
        self.database = database

    def add(self, task: ResearchTask, initial_event: ResearchEvent) -> None:
        row = ResearchTaskRow(
            id=str(task.id), question=task.question, goal=task.goal,
            original_language=task.original_language, status=task.status.value,
            budget=task.budget.model_dump(mode="json"), current_round=task.current_round,
            created_at=task.created_at, updated_at=task.updated_at,
        )
        row.sub_questions = [self._sub_question_to_row(item) for item in task.sub_questions]
        row.events = [self._event_to_row(initial_event)]
        with self.database.session_factory.begin() as session:
            session.add(row)
            session.flush()
            session.add_all(
                QuestionDependencyRow(sub_question_id=str(item.id), depends_on_id=str(dep_id))
                for item in task.sub_questions
                for dep_id in item.depends_on
            )

    def get(self, research_id: UUID) -> ResearchTask:
        with self.database.session_factory() as session:
            row = session.scalar(
                select(ResearchTaskRow)
                .where(ResearchTaskRow.id == str(research_id))
                .options(selectinload(ResearchTaskRow.sub_questions))
            )
            if row is None:
                raise ResearchNotFound(str(research_id))
            qids = [item.id for item in row.sub_questions]
            dep_rows = session.scalars(
                select(QuestionDependencyRow).where(QuestionDependencyRow.sub_question_id.in_(qids))
            ).all()
            deps: dict[str, list[UUID]] = {item_id: [] for item_id in qids}
            for dep in dep_rows:
                deps[dep.sub_question_id].append(UUID(dep.depends_on_id))
            return self._to_domain(row, deps)

    def transition(self, task: ResearchTask, event_type: str, payload: dict) -> ResearchEvent:
        with self.database.session_factory.begin() as session:
            row = session.get(ResearchTaskRow, str(task.id))
            if row is None:
                raise ResearchNotFound(str(task.id))
            seq = session.scalar(
                select(func.coalesce(func.max(ResearchEventRow.sequence), 0)).where(
                    ResearchEventRow.research_id == str(task.id)
                )
            )
            event = ResearchEvent(
                research_id=task.id, event_type=event_type, sequence=int(seq) + 1, payload=payload
            )
            row.status, row.updated_at = task.status.value, task.updated_at
            session.add(self._event_to_row(event))
            return event

    def apply_plan(self, research_id: UUID, plan: ResearchPlan) -> None:
        with self.database.session_factory.begin() as session:
            row = session.get(ResearchTaskRow, str(research_id))
            if row is None:
                raise ResearchNotFound(str(research_id))
            if row.sub_questions:
                raise ValueError("research task already has a persisted plan")
            row.original_language = plan.original_language
            row.status = ResearchStatus.PLANNED.value
            row.sub_questions = [
                SubQuestionRow(
                    id=str(item.id), research_id=str(research_id), ordinal=index,
                    objective=item.objective, evidence_requirements=item.evidence_requirements,
                    target_languages=sorted(
                        {q.language for q in plan.queries if q.sub_question_id == item.id}
                    ),
                    target_sources=list(dict.fromkeys(
                        s for q in plan.queries if q.sub_question_id == item.id for s in q.sources
                    )),
                    completed=False, unresolved_questions=[],
                )
                for index, item in enumerate(plan.sub_questions)
            ]
            session.flush()
            session.add_all(
                QuestionDependencyRow(sub_question_id=str(item.id), depends_on_id=str(dep_id))
                for item in plan.sub_questions
                for dep_id in item.depends_on
            )
            session.add_all(
                QueryVariantRow(
                    id=str(q.id), research_id=str(research_id),
                    sub_question_id=str(q.sub_question_id), language=q.language,
                    query=q.query, expansion_round=1, canonical_terms=[],
                    sources=q.sources, purpose=q.purpose,
                )
                for q in plan.queries
            )
            self._append_event(
                session, research_id, "SEARCH_PLAN_CREATED",
                {"sub_questions_count": len(plan.sub_questions),
                 "queries_count": len(plan.queries)},
            )

    def persist_search_response(self, query_id: UUID, response: QuickSearchResponse) -> None:
        with self.database.session_factory.begin() as session:
            query = session.get(QueryVariantRow, str(query_id))
            if query is None:
                raise LookupError(f"query variant not found: {query_id}")
            for rank, merged in enumerate(response.results, start=1):
                existing = session.scalar(
                    select(SearchResultRow).where(
                        SearchResultRow.canonical_key == merged.canonical_key
                    )
                )
                if existing is None:
                    result = merged.primary
                    existing = SearchResultRow(
                        id=str(result.id), canonical_key=merged.canonical_key,
                        canonical_url=str(result.url), source_id=result.source_id,
                        adapter_id=result.adapter_id, channel=result.channel.value,
                        result_type=result.result_type, title=result.title,
                        original_language=result.original_language, snippet=result.snippet,
                        published_at=result.published_at, retrieved_at=result.retrieved_at,
                        authors=result.authors, external_identifiers=result.external_identifiers,
                        raw_payload={
                            "primary": result.raw_payload,
                            "occurrences": [compact_occurrence(o) for o in merged.occurrences],
                        },
                    )
                    session.add(existing)
                    session.flush()
                existing.result_type = select_richer_result_type(
                    existing.result_type, merged.occurrences
                )
                existing.raw_payload = merge_compacted_raw_payload(
                    existing.raw_payload, query_id, merged.occurrences
                )
                if session.get(QueryResultDiscoveryRow, (str(query_id), existing.id)) is None:
                    session.add(
                        QueryResultDiscoveryRow(
                            query_id=str(query_id), result_id=existing.id, rank=rank
                        )
                    )
            query.status = "failed" if not response.results and response.failures else "completed"
            query.result_count, query.failure_count = len(response.results), len(response.failures)
            query.completed_at = datetime.now(UTC)

    def mark_query_started(self, query_id: UUID) -> None:
        with self.database.session_factory.begin() as session:
            query = session.get(QueryVariantRow, str(query_id))
            if query is None:
                raise LookupError(f"query variant not found: {query_id}")
            query.status, query.attempts, query.completed_at = "running", query.attempts + 1, None

    def pending_query_ids(self, research_id: UUID) -> set[UUID]:
        with self.database.session_factory() as session:
            rows = session.scalars(
                select(QueryVariantRow.id).where(
                    QueryVariantRow.research_id == str(research_id),
                    QueryVariantRow.status != "completed",
                )
            ).all()
            return {UUID(identifier) for identifier in rows}

    def query_progress(self, research_id: UUID) -> dict[str, int]:
        with self.database.session_factory() as session:
            rows = session.execute(
                select(QueryVariantRow.status, func.count(QueryVariantRow.id))
                .where(QueryVariantRow.research_id == str(research_id))
                .group_by(QueryVariantRow.status)
            ).all()
            counts = {status: int(count) for status, count in rows}
            with_results = session.scalar(
                select(func.count(QueryVariantRow.id)).where(
                    QueryVariantRow.research_id == str(research_id),
                    QueryVariantRow.result_count > 0,
                )
            )
            return {
                "total": sum(counts.values()), "pending": counts.get("pending", 0),
                "running": counts.get("running", 0), "completed": counts.get("completed", 0),
                "failed": counts.get("failed", 0), "cancelled": counts.get("cancelled", 0),
                "with_results": int(with_results or 0),
            }

    def cancel_unfinished_queries(self, research_id: UUID) -> None:
        with self.database.session_factory.begin() as session:
            session.execute(
                update(QueryVariantRow)
                .where(
                    QueryVariantRow.research_id == str(research_id),
                    QueryVariantRow.status.in_({"pending", "running", "failed"}),
                )
                .values(status="cancelled", completed_at=datetime.now(UTC))
            )

    def reconcile_cancelled_queries(self) -> int:
        """Repair unfinished query markers left by a process exit during cancellation."""
        with self.database.session_factory.begin() as session:
            cancelled = select(ResearchTaskRow.id).where(
                ResearchTaskRow.status == ResearchStatus.CANCELLED.value
            )
            res = session.execute(
                update(QueryVariantRow)
                .where(
                    QueryVariantRow.research_id.in_(cancelled),
                    QueryVariantRow.status.in_({"pending", "running", "failed"}),
                )
                .values(status="cancelled", completed_at=datetime.now(UTC))
            )
            return int(res.rowcount or 0)

    def reset_running_queries(self, research_id: UUID) -> int:
        """Return interrupted in-flight queries to pending for a later continuation."""
        with self.database.session_factory.begin() as session:
            res = session.execute(
                update(QueryVariantRow)
                .where(
                    QueryVariantRow.research_id == str(research_id),
                    QueryVariantRow.status == "running",
                )
                .values(status="pending", completed_at=None)
            )
            return int(res.rowcount or 0)

    def covered_sub_question_ids(self, research_id: UUID) -> set[UUID]:
        with self.database.session_factory() as session:
            rows = session.scalars(
                select(QueryVariantRow.sub_question_id)
                .join(
                    QueryResultDiscoveryRow,
                    QueryResultDiscoveryRow.query_id == QueryVariantRow.id,
                )
                .where(QueryVariantRow.research_id == str(research_id))
                .distinct()
            ).all()
            return {UUID(identifier) for identifier in rows}

    def update_current_round(self, research_id: UUID, round_number: int) -> None:
        with self.database.session_factory.begin() as session:
            row = session.get(ResearchTaskRow, str(research_id))
            if row is None:
                raise ResearchNotFound(str(research_id))
            row.current_round, row.updated_at = round_number, datetime.now(UTC)

    def add_query_variant(
        self, research_id: UUID, query: PlannedQuery, expansion_round: int
    ) -> None:
        with self.database.session_factory.begin() as session:
            session.add(
                QueryVariantRow(
                    id=str(query.id), research_id=str(research_id),
                    sub_question_id=str(query.sub_question_id), language=query.language,
                    query=query.query, expansion_round=expansion_round,
                    canonical_terms=[], sources=query.sources, purpose=query.purpose,
                )
            )

    def load_plan(self, research_id: UUID) -> ResearchPlan:
        task = self.get(research_id)
        with self.database.session_factory() as session:
            rows = session.scalars(
                select(QueryVariantRow)
                .where(QueryVariantRow.research_id == str(research_id))
                .order_by(QueryVariantRow.expansion_round, QueryVariantRow.id)
            ).all()
        categories_by_id = {question.id: set() for question in task.sub_questions}
        return ResearchPlan(
            question=task.question,
            original_language=task.original_language,
            sub_questions=[
                PlannedSubQuestion(
                    id=q.id, objective=q.objective, categories=categories_by_id[q.id],
                    evidence_requirements=q.evidence_requirements, depends_on=q.depends_on,
                )
                for q in task.sub_questions
            ],
            queries=[
                PlannedQuery(
                    id=UUID(row.id), sub_question_id=UUID(row.sub_question_id),
                    language=row.language, query=row.query,
                    sources=row.sources, purpose=row.purpose,
                )
                for row in rows
            ],
            budget=task.budget,
        )

    def search_summary(self, research_id: UUID) -> dict:
        with self.database.session_factory() as session:
            query_count = session.scalar(
                select(func.count(QueryVariantRow.id)).where(
                    QueryVariantRow.research_id == str(research_id)
                )
            )
            result_count = session.scalar(
                select(func.count(func.distinct(QueryResultDiscoveryRow.result_id)))
                .join(QueryVariantRow, QueryVariantRow.id == QueryResultDiscoveryRow.query_id)
                .where(QueryVariantRow.research_id == str(research_id))
            )
            return {"queries": int(query_count or 0), "unique_results": int(result_count or 0)}

    def record_event(self, research_id: UUID, event_type: str, payload: dict) -> None:
        with self.database.session_factory.begin() as session:
            if session.get(ResearchTaskRow, str(research_id)) is None:
                raise ResearchNotFound(str(research_id))
            self._append_event(session, research_id, event_type, payload)

    def update_sub_question_coverage(self, research_id: UUID, covered_ids: set[UUID]) -> None:
        with self.database.session_factory.begin() as session:
            rows = session.scalars(
                select(SubQuestionRow).where(SubQuestionRow.research_id == str(research_id))
            ).all()
            for row in rows:
                row.completed = UUID(row.id) in covered_ids
                row.unresolved_questions = [] if row.completed else ["本轮未找到足够的独立有效结果"]

    def coverage_matrix(self, research_id: UUID) -> list[dict]:
        task = self.get(research_id)
        return [
            {
                "sub_question_id": str(q.id), "objective": q.objective,
                "languages": q.target_languages, "sources": q.target_sources,
                "completed": q.completed, "unresolved_questions": q.unresolved_questions,
            }
            for q in task.sub_questions
        ]

    @staticmethod
    def _append_event(session, research_id: UUID, event_type: str, payload: dict) -> None:
        sequence = session.scalar(
            select(func.coalesce(func.max(ResearchEventRow.sequence), 0)).where(
                ResearchEventRow.research_id == str(research_id)
            )
        )
        session.add(
            SqlResearchRepository._event_to_row(
                ResearchEvent(
                    research_id=research_id, event_type=event_type,
                    sequence=int(sequence) + 1, payload=payload,
                )
            )
        )

    def events(self, research_id: UUID) -> list[ResearchEvent]:
        with self.database.session_factory() as session:
            rows = session.scalars(
                select(ResearchEventRow)
                .where(ResearchEventRow.research_id == str(research_id))
                .order_by(ResearchEventRow.sequence)
            ).all()
            return [
                ResearchEvent(
                    id=UUID(row.id), research_id=UUID(row.research_id),
                    event_type=row.event_type, sequence=row.sequence,
                    occurred_at=row.occurred_at, payload=row.payload,
                )
                for row in rows
            ]

    @staticmethod
    def _sub_question_to_row(item: SubQuestion) -> SubQuestionRow:
        return SubQuestionRow(
            id=str(item.id), research_id=str(item.research_id), ordinal=item.ordinal,
            objective=item.objective, evidence_requirements=item.evidence_requirements,
            target_languages=item.target_languages, target_sources=item.target_sources,
            completed=item.completed, unresolved_questions=item.unresolved_questions,
        )

    @staticmethod
    def _event_to_row(event: ResearchEvent) -> ResearchEventRow:
        return ResearchEventRow(
            id=str(event.id), research_id=str(event.research_id),
            event_type=event.event_type, sequence=event.sequence,
            occurred_at=event.occurred_at, payload=event.payload,
        )

    @staticmethod
    def _to_domain(row: ResearchTaskRow, dependencies: dict[str, list[UUID]]) -> ResearchTask:
        return ResearchTask(
            id=UUID(row.id), question=row.question, goal=row.goal,
            original_language=row.original_language, status=ResearchStatus(row.status),
            budget=ResearchBudget.model_validate(row.budget), current_round=row.current_round,
            created_at=row.created_at, updated_at=row.updated_at,
            sub_questions=[
                SubQuestion(
                    id=UUID(item.id), research_id=UUID(item.research_id), ordinal=item.ordinal,
                    objective=item.objective, evidence_requirements=item.evidence_requirements,
                    target_languages=item.target_languages, target_sources=item.target_sources,
                    depends_on=dependencies[item.id], completed=item.completed,
                    unresolved_questions=item.unresolved_questions,
                )
                for item in row.sub_questions
            ],
        )
