import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import select

from omnisearch.domain.enums import Channel
from omnisearch.domain.models import SearchResult
from omnisearch.services.search import QuickSearchCommand
from omnisearch.storage.tables import (
    QueryResultDiscoveryRow,
    QueryVariantRow,
    ResultDocumentRow,
    SearchResultRow,
)

_TYPE_PRIORITY = {
    "repository": 0, "paper": 0, "patent": 0,
    "documentation": 1, "web_page": 2, "web": 2, "post": 3, "discussion": 3,
}
_CANDIDATE_TYPE_PRIORITY = {
    "paper": 0, "repository": 0, "patent": 0,
    "documentation": 1, "web": 2, "discussion": 3,
}
_CANDIDATE_SOURCE_PRIORITY = {
    "arxiv": 0, "github": 0, "gitlab": 0, "google_patents": 0,
    "crossref": 1, "openalex": 1, "semantic_scholar": 1, "google_scholar": 1,
}
_GENERIC_ANCHORS = {
    "audio", "detection", "frequency", "localization", "method", "music",
    "neural", "official", "open", "project", "source", "temporal", "technology",
}
_STOPWORDS = {
    "about", "algorithm", "documentation", "github", "implementation", "official",
    "open", "paper", "research", "source", "technical", "technology", "using", "with",
}
_CJK_STOPWORDS = {"什么", "如何", "哪些", "使用", "相关", "实现", "技术"}


def select_richer_result_type(current: str, occurrences: list[SearchResult]) -> str:
    richer_types = {occurrence.result_type for occurrence in occurrences}
    return min({current, *richer_types}, key=lambda v: _TYPE_PRIORITY.get(v, 1))


def compact_occurrence(occurrence: SearchResult) -> dict[str, Any]:
    return {
        "id": str(occurrence.id),
        "source_id": occurrence.source_id,
        "adapter_id": occurrence.adapter_id,
        "channel": occurrence.channel.value,
        "result_type": occurrence.result_type,
        "title": occurrence.title,
        "url": str(occurrence.url),
    }


def compact_discovery(occurrence: SearchResult) -> dict[str, Any]:
    return {
        "source_id": occurrence.source_id,
        "adapter_id": occurrence.adapter_id,
        "channel": occurrence.channel.value,
        "url": str(occurrence.url),
    }


def _compact_stored_occurrence(item: dict[str, Any]) -> dict[str, Any]:
    compact = {
        "id": str(item.get("id") or ""),
        "source_id": item.get("source_id"),
        "adapter_id": item.get("adapter_id"),
        "channel": item.get("channel"),
        "result_type": item.get("result_type"),
        "title": item.get("title"),
        "url": str(item.get("url") or ""),
    }
    return {k: v for k, v in compact.items() if v is not None}


def merge_compacted_raw_payload(
    existing_payload: dict[str, Any] | None,
    query_id: UUID,
    merged_occurrences: list[SearchResult],
) -> dict[str, Any]:
    raw_payload = dict(existing_payload or {})
    occurrences = [
        _compact_stored_occurrence(item)
        for item in (raw_payload.get("occurrences") or [])
        if isinstance(item, dict)
    ]
    known = {(i.get("source_id"), i.get("adapter_id"), str(i.get("url", ""))) for i in occurrences}
    for occurrence in merged_occurrences:
        serialized = compact_occurrence(occurrence)
        key = (
            serialized.get("source_id"),
            serialized.get("adapter_id"),
            str(serialized.get("url", "")),
        )
        if key not in known:
            occurrences.append(serialized)
            known.add(key)
    discoveries = dict(raw_payload.get("discoveries") or {})
    discoveries[str(query_id)] = [compact_discovery(o) for o in merged_occurrences]
    raw_payload["occurrences"] = occurrences
    raw_payload["discoveries"] = discoveries
    return raw_payload


class ResearchRankingMixin:
    """Query coverage, relevance scoring, candidate selection, and result projection helpers."""

    def evidence_coverage(self, research_id: UUID) -> dict[UUID, dict[str, set[str]]]:
        with self.database.session_factory() as session:
            rows = session.execute(
                select(QueryVariantRow.id, QueryVariantRow.sub_question_id, SearchResultRow)
                .join(
                    QueryResultDiscoveryRow,
                    QueryResultDiscoveryRow.query_id == QueryVariantRow.id,
                )
                .join(SearchResultRow, SearchResultRow.id == QueryResultDiscoveryRow.result_id)
                .where(QueryVariantRow.research_id == str(research_id))
                .distinct()
            ).all()
        coverage: dict[UUID, dict[str, set[str]]] = {}
        for query_id, sub_question_id, result in rows:
            item = coverage.setdefault(
                UUID(sub_question_id),
                {"sources": set(), "channels": set(), "result_types": set(), "hosts": set()},
            )
            item["result_types"].add(result.result_type)
            host = (urlsplit(result.canonical_url).hostname or "").lower()
            if host:
                item["hosts"].add(host)
            raw_payload = result.raw_payload or {}
            occurrences = (raw_payload.get("discoveries") or {}).get(query_id) or []
            if not occurrences:
                occurrences = raw_payload.get("occurrences") or [
                    {"source_id": result.source_id, "channel": result.channel}
                ]
            for occ in occurrences:
                if occ.get("source_id"):
                    item["sources"].add(occ["source_id"])
                if occ.get("channel"):
                    item["channels"].add(occ["channel"])
        return coverage

    def acquired_evidence_coverage(self, research_id: UUID) -> dict[UUID, dict[str, set[str]]]:
        """Return fetched result types and hosts per sub-question."""
        with self.database.session_factory() as session:
            rows = session.execute(
                select(
                    QueryVariantRow.sub_question_id,
                    SearchResultRow.result_type,
                    SearchResultRow.canonical_url,
                )
                .join(
                    QueryResultDiscoveryRow,
                    QueryResultDiscoveryRow.query_id == QueryVariantRow.id,
                )
                .join(SearchResultRow, SearchResultRow.id == QueryResultDiscoveryRow.result_id)
                .join(ResultDocumentRow, ResultDocumentRow.result_id == SearchResultRow.id)
                .where(
                    QueryVariantRow.research_id == str(research_id),
                    ResultDocumentRow.research_id == str(research_id),
                )
                .distinct()
            ).all()
        coverage: dict[UUID, dict[str, set[str]]] = {}
        for sub_question_id, result_type, canonical_url in rows:
            item = coverage.setdefault(
                UUID(sub_question_id), {"result_types": set(), "hosts": set()}
            )
            item["result_types"].add(result_type)
            host = (urlsplit(canonical_url).hostname or "").lower()
            if host:
                item["hosts"].add(host)
        return coverage

    def recent_exact_search_results(
        self, source_id: str, command: QuickSearchCommand, *, max_age_hours: int = 24
    ) -> list[SearchResult]:
        """Load recent exact-query results only after a live provider failure."""
        cutoff = datetime.now(UTC) - timedelta(hours=max_age_hours)
        recovery_suffix = " primary source verification"
        query_candidates = [command.query]
        if command.query.endswith(recovery_suffix):
            query_candidates.append(command.query.removesuffix(recovery_suffix))
        lang_filter = (QueryVariantRow.language == command.language,) if command.language else ()
        with self.database.session_factory() as session:
            rows = session.execute(
                select(SearchResultRow, QueryResultDiscoveryRow.rank)
                .join(
                    QueryResultDiscoveryRow,
                    QueryResultDiscoveryRow.result_id == SearchResultRow.id,
                )
                .join(QueryVariantRow, QueryVariantRow.id == QueryResultDiscoveryRow.query_id)
                .where(
                    QueryVariantRow.query.in_(query_candidates),
                    QueryVariantRow.completed_at >= cutoff,
                    SearchResultRow.source_id == source_id,
                    *lang_filter,
                )
                .order_by(QueryVariantRow.completed_at.desc(), QueryResultDiscoveryRow.rank)
            ).all()
        results: list[SearchResult] = []
        seen: set[str] = set()
        for row, _rank in rows:
            if row.canonical_key in seen:
                continue
            seen.add(row.canonical_key)
            results.append(
                SearchResult(
                    id=UUID(row.id),
                    source_id=row.source_id,
                    adapter_id=row.adapter_id,
                    channel=Channel(row.channel),
                    result_type=row.result_type,
                    title=row.title,
                    url=row.canonical_url,
                    original_language=row.original_language,
                    snippet=row.snippet,
                    published_at=row.published_at,
                    retrieved_at=row.retrieved_at,
                    authors=row.authors,
                    external_identifiers=row.external_identifiers,
                    raw_payload=dict(row.raw_payload or {}),
                )
            )
            if len(results) >= command.max_results_per_source:
                break
        return results

    def result_urls(self, research_id: UUID, limit: int) -> list[str]:
        with self.database.session_factory() as session:
            rows = session.scalars(
                select(SearchResultRow)
                .join(
                    QueryResultDiscoveryRow,
                    QueryResultDiscoveryRow.result_id == SearchResultRow.id,
                )
                .join(QueryVariantRow, QueryVariantRow.id == QueryResultDiscoveryRow.query_id)
                .where(QueryVariantRow.research_id == str(research_id))
                .order_by(QueryResultDiscoveryRow.rank)
            ).all()
            return list(dict.fromkeys(row.canonical_url for row in rows))[:limit]

    def acquisition_candidates(self, research_id: UUID, limit: int) -> list[dict]:
        """Prefer original papers, code and patents that have not been fetched yet."""
        with self.database.session_factory() as session:
            acquired = set(
                session.scalars(
                    select(ResultDocumentRow.result_id).where(
                        ResultDocumentRow.research_id == str(research_id)
                    )
                ).all()
            )
            query_rows = session.execute(
                select(
                    QueryVariantRow.id, QueryVariantRow.query, QueryVariantRow.sub_question_id
                ).where(QueryVariantRow.research_id == str(research_id))
            ).all()
        query_context = {
            row.id: {
                "query": row.query,
                "sub_question_id": row.sub_question_id,
                "terms": self._relevance_terms(row.query),
                "anchors": self._anchor_terms(row.query),
            }
            for row in query_rows
        }
        pending = [
            record for record in self.result_records(research_id, 10000)
            if record["result_id"] not in acquired
        ]
        for record in pending:
            contexts = [
                query_context[item] for item in record["query_ids"] if item in query_context
            ]
            record["relevance_score"] = max(
                (self._query_relevance_score(record, ctx) for ctx in contexts), default=0
            )
            title_terms = self._relevance_terms(f"{record['title']} {record.get('snippet') or ''}")
            record["anchor_matches"] = max(
                (len(ctx["anchors"] & title_terms) for ctx in contexts), default=0
            )
            host_labels = set((urlsplit(record["url"]).hostname or "").lower().split("."))
            record["entity_domain_match"] = any(ctx["anchors"] & host_labels for ctx in contexts)
            record["sub_question_ids"] = list(
                dict.fromkeys(ctx["sub_question_id"] for ctx in contexts)
            )
        pending.sort(
            key=lambda rec: (
                -int(rec["entity_domain_match"]),
                -int(rec["anchor_matches"] > 0),
                -rec["relevance_score"],
                _CANDIDATE_TYPE_PRIORITY.get(rec["result_type"], 2),
                _CANDIDATE_SOURCE_PRIORITY.get(rec["source_id"], 2),
                rec.get("best_rank") or 10000,
            )
        )
        pool = [rec for rec in pending if rec["anchor_matches"] > 0] or pending
        selected: list[dict] = []
        selected_ids: set[str] = set()
        sub_questions = list(
            dict.fromkeys(ctx["sub_question_id"] for ctx in query_context.values())
        )
        for _ in range(2):
            for sq_id in sub_questions:
                candidate = next(
                    (
                        r
                        for r in pool
                        if r["result_id"] not in selected_ids and sq_id in r["sub_question_ids"]
                    ),
                    None,
                )
                if candidate is not None:
                    selected.append(candidate)
                    selected_ids.add(candidate["result_id"])
                    if len(selected) >= limit:
                        return selected
        selected.extend(rec for rec in pool if rec["result_id"] not in selected_ids)
        return selected[:limit]

    @classmethod
    def _query_relevance_score(cls, record: dict, context: dict) -> int:
        score = cls._relevance_score(record, context["terms"])
        text = f"{record['title']} {record.get('snippet') or ''}".lower()
        anchor_matches = {term for term in context["anchors"] if term in text}
        query_text = context["query"].lower()
        phrase_bonus = sum(
            60 for phrase in ("audio watermark", "hidden watermark", "source code")
            if phrase in query_text and phrase in text
        )
        return score + len(anchor_matches) * 40 + phrase_bonus

    @staticmethod
    def _anchor_terms(text: str) -> set[str]:
        return {
            token
            for token in re.findall(r"[a-z][a-z0-9_.+-]{3,}", text.lower())
            if token not in _GENERIC_ANCHORS
        }

    @staticmethod
    def _relevance_score(record: dict, terms: set[str]) -> int:
        text = f"{record['title']} {record.get('snippet') or ''}".lower()
        matched = {term for term in terms if term in text}
        return sum(min(len(term), 12) for term in matched) + len(matched) ** 2 * 8

    @staticmethod
    def _relevance_terms(text: str) -> set[str]:
        lowered = text.lower()
        terms = {
            token
            for token in re.findall(r"[a-z][a-z0-9_.+-]{2,}", lowered)
            if token not in _STOPWORDS
        }
        for sequence in re.findall(r"[\u3400-\u9fff]{2,}", lowered):
            for size in (2, 3, 4):
                terms.update(
                    sequence[i : i + size]
                    for i in range(max(0, len(sequence) - size + 1))
                    if sequence[i : i + size] not in _CJK_STOPWORDS
                )
        return terms

    def result_records(self, research_id: UUID, limit: int) -> list[dict]:
        with self.database.session_factory() as session:
            rows = session.execute(
                select(SearchResultRow, QueryResultDiscoveryRow)
                .join(
                    QueryResultDiscoveryRow,
                    QueryResultDiscoveryRow.result_id == SearchResultRow.id,
                )
                .join(QueryVariantRow, QueryVariantRow.id == QueryResultDiscoveryRow.query_id)
                .where(QueryVariantRow.research_id == str(research_id))
                .order_by(QueryResultDiscoveryRow.rank)
            ).all()
            records: dict[str, dict] = {}
            for row, discovery in rows:
                record = records.setdefault(
                    row.id,
                    {
                        "result_id": row.id,
                        "canonical_key": row.canonical_key,
                        "url": row.canonical_url,
                        "title": row.title,
                        "snippet": row.snippet,
                        "source_id": row.source_id,
                        "adapter_id": row.adapter_id,
                        "channel": row.channel,
                        "result_type": row.result_type,
                        "original_language": row.original_language,
                        "published_at": row.published_at.isoformat() if row.published_at else None,
                        "authors": row.authors,
                        "external_identifiers": row.external_identifiers,
                        "best_rank": discovery.rank,
                        "query_ids": [],
                    },
                )
                if discovery.rank is not None:
                    curr = record["best_rank"]
                    record["best_rank"] = (
                        discovery.rank if curr is None else min(curr, discovery.rank)
                    )
                record["query_ids"].append(discovery.query_id)
            return list(records.values())[:limit]
