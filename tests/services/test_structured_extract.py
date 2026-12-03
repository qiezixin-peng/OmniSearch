from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from omnisearch.core.research.coordinator import ResearchCoordinator
from omnisearch.domain.enums import EvidenceLevel
from omnisearch.domain.models import ResearchCreate
from omnisearch.services.acquisition import AcquiredDocument
from omnisearch.services.structured_extract import (
    StructuredExtractionService,
    StructuredExtractRequest,
)
from omnisearch.storage.database import Database
from omnisearch.storage.documents import DocumentRepository
from omnisearch.storage.repository import SqlResearchRepository
from omnisearch.storage.tables import SearchResultRow


class FakeAcquisition:
    def __init__(self, docs: dict[str, AcquiredDocument] | None = None) -> None:
        self.docs = docs or {}

    async def fetch(self, command):
        return self.docs[str(command.url)]


class FakeGateway:
    def __init__(self, payload: dict | None = None, error: Exception | None = None) -> None:
        self.payload = payload
        self.error = error
        self.calls: list[tuple[str, dict, list]] = []

    async def extract_json(self, prompt: str, schema: dict, passages: list[dict]) -> dict:
        self.calls.append((prompt, schema, passages))
        if self.error is not None:
            raise self.error
        return self.payload or {}


def _setup_repo(tmp_path: Path) -> tuple[Database, DocumentRepository, SqlResearchRepository]:
    database = Database(f"sqlite:///{(tmp_path / 'extract.db').as_posix()}")
    database.create_schema()
    docs = DocumentRepository(database, chunk_size=220, overlap=20)
    repo = SqlResearchRepository(database)
    return database, docs, repo


@pytest.mark.asyncio
async def test_deterministic_extraction_tables_patterns_types_and_e1_provenance(
    tmp_path: Path,
) -> None:
    database, docs, _ = _setup_repo(tmp_path)
    try:
        stored = docs.store(
            AcquiredDocument(
                url="https://docs.python.org/3/library/asyncio.html",
                final_url="https://docs.python.org/3/library/asyncio.html",
                content_type="text/html",
                acquisition_mode="http",
                text=(
                    "# Asyncio Guide\n\n"
                    "**release_version**: v3.14.2\n"
                    "supported_os: Linux, macOS, Windows\n\n"
                    "| Metric | Value |\n"
                    "| --- | --- |\n"
                    "| **workers** | 8 |\n"
                    "| enabled | true |\n"
                ),
            )
        )
        service = StructuredExtractionService(FakeAcquisition(), docs)
        schema = {
            "type": "object",
            "properties": {
                "release_version": {"type": "string", "pattern": r"v\d+\.\d+\.\d+"},
                "workers": {"type": "integer"},
                "enabled": {"type": "boolean"},
                "supported_os": {"type": "array", "items": {"type": "string"}},
                "missing_field": {"type": "string"},
            },
            "required": ["release_version", "missing_field"],
        }
        result = await service.extract(
            StructuredExtractRequest(
                schema_definition=schema,
                document_ids=[stored.document_id],
                use_model=False,
            )
        )

        assert result.extractor_mode == "deterministic"
        assert result.data["release_version"] == "v3.14.2"
        assert result.data["workers"] == 8
        assert result.data["enabled"] is True
        assert result.data["supported_os"] == ["Linux", "macOS", "Windows"]
        assert result.missing_required_fields == ["missing_field"]
        assert result.validation_errors

        citations = {c.field_path: c for c in result.citations}
        assert {"release_version", "workers", "enabled", "supported_os"} <= set(citations)
        ver_cit = citations["release_version"]
        assert ver_cit.evidence_level == EvidenceLevel.E1
        assert ver_cit.document_id == str(stored.document_id)
        assert ver_cit.end_offset > ver_cit.start_offset
        assert "v3.14.2" in ver_cit.excerpt
    finally:
        database.engine.dispose()


@pytest.mark.asyncio
async def test_model_extraction_grounds_offsets_and_falls_back_on_error(tmp_path: Path) -> None:
    database, docs, _ = _setup_repo(tmp_path)
    try:
        stored = docs.store(
            AcquiredDocument(
                url="https://github.com/example/omnisearch",
                final_url="https://github.com/example/omnisearch",
                content_type="text/html",
                acquisition_mode="http",
                text=(
                    "OmniSearch repository.\n"
                    "license: MIT\n"
                    "The project supports Python 3.12+ and local SQLite persistence."
                ),
            )
        )
        gateway = FakeGateway(
            payload={
                "data": {"license": "MIT", "runtime": "Python 3.12+"},
                "evidence": [
                    {
                        "field_path": "license",
                        "passage_index": 0,
                        "excerpt": "license: MIT",
                    },
                    {
                        "field_path": "runtime",
                        "passage_index": 0,
                        "excerpt": "Python 3.12+",
                    },
                ],
            }
        )
        service = StructuredExtractionService(FakeAcquisition(), docs, model_gateway=gateway)
        schema = {
            "type": "object",
            "properties": {
                "license": {"type": "string"},
                "runtime": {"type": "string"},
            },
            "required": ["license", "runtime"],
        }
        result = await service.extract(
            StructuredExtractRequest(
                schema_definition=schema,
                prompt="Extract license and runtime",
                document_ids=[stored.document_id],
                strict_validation=True,
            )
        )
        assert result.extractor_mode == "model"
        assert result.data == {"license": "MIT", "runtime": "Python 3.12+"}
        assert result.validation_errors == []
        citations = {c.field_path: c for c in result.citations}
        assert citations["runtime"].evidence_level == EvidenceLevel.E1
        assert citations["runtime"].excerpt == "Python 3.12+"

        broken = StructuredExtractionService(
            FakeAcquisition(), docs, model_gateway=FakeGateway(error=RuntimeError("timeout"))
        )
        fallback = await broken.extract(
            StructuredExtractRequest(
                schema_definition={
                    "type": "object",
                    "properties": {"license": {"type": "string"}},
                },
                document_ids=[stored.document_id],
            )
        )
        assert fallback.extractor_mode == "deterministic"
        assert fallback.data["license"] == "MIT"
    finally:
        database.engine.dispose()


@pytest.mark.asyncio
async def test_extracts_from_research_id_and_strict_validation_raises(tmp_path: Path) -> None:
    database, docs, repo = _setup_repo(tmp_path)
    try:
        coordinator = ResearchCoordinator(repo)
        task = coordinator.create(ResearchCreate(question="Check pricing"))
        result_id = uuid4()
        now = datetime.now(UTC)
        with database.session_factory.begin() as session:
            session.add(
                SearchResultRow(
                    id=str(result_id),
                    canonical_key=f"url:https://github.com/example/pricing/{result_id}",
                    canonical_url="https://github.com/example/pricing",
                    source_id="github",
                    adapter_id="github_api",
                    channel="api",
                    result_type="repository",
                    title="Pricing",
                    original_language="en",
                    snippet="Enterprise pricing",
                    published_at=None,
                    retrieved_at=now,
                    authors=[],
                    external_identifiers={},
                    raw_payload={},
                )
            )
        docs.store(
            AcquiredDocument(
                url="https://github.com/example/pricing",
                final_url="https://github.com/example/pricing",
                content_type="text/markdown",
                acquisition_mode="http",
                text="plan: Enterprise\nprice_usd: 99.5\n",
            ),
            research_id=task.id,
            result_id=result_id,
        )
        service = StructuredExtractionService(FakeAcquisition(), docs)
        res = await service.extract(
            StructuredExtractRequest(
                schema_definition={
                    "type": "object",
                    "properties": {
                        "plan": {"type": "string"},
                        "price_usd": {"type": "number"},
                    },
                    "required": ["plan", "price_usd"],
                },
                research_id=task.id,
                use_model=False,
                strict_validation=True,
            )
        )
        assert res.data == {"plan": "Enterprise", "price_usd": 99.5}
        assert len(res.documents_used) == 1

        with pytest.raises(ValueError, match="schema validation failed"):
            await service.extract(
                StructuredExtractRequest(
                    schema_definition={
                        "type": "object",
                        "properties": {"must_exist": {"type": "string"}},
                        "required": ["must_exist"],
                    },
                    research_id=task.id,
                    use_model=False,
                    strict_validation=True,
                )
            )
    finally:
        database.engine.dispose()
