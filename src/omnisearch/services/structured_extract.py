from typing import Any, Literal
from uuid import UUID

import jsonschema
from pydantic import Field, HttpUrl, model_validator

from omnisearch.core.evidence import EvidenceEvaluator, EvidenceItem
from omnisearch.domain.enums import EvidenceLevel
from omnisearch.domain.models import StrictModel
from omnisearch.services.acquisition import AcquisitionRequest, DocumentAcquisitionService
from omnisearch.services.structured_extract_helpers import (
    collect_missing_required,
    flatten_leaf_values,
    ground_model_field,
    infer_source_and_type,
    match_field_in_chunk,
)
from omnisearch.storage.documents import DocumentRepository


class StructuredExtractRequest(StrictModel):
    schema_definition: dict[str, Any]
    prompt: str = Field(default="", max_length=2000)
    urls: list[HttpUrl] = Field(default_factory=list, max_length=20)
    document_ids: list[UUID] = Field(default_factory=list, max_length=20)
    research_id: UUID | None = None
    use_model: bool = True
    strict_validation: bool = False

    @model_validator(mode="after")
    def validate_inputs(self) -> "StructuredExtractRequest":
        if not self.urls and not self.document_ids and self.research_id is None:
            raise ValueError("at least one of urls, document_ids, or research_id is required")
        if (
            self.schema_definition.get("type") != "object"
            or not isinstance(self.schema_definition.get("properties"), dict)
            or not self.schema_definition["properties"]
        ):
            raise ValueError(
                "schema_definition must be a JSON Schema object with non-empty properties"
            )
        try:
            jsonschema.Draft202012Validator.check_schema(self.schema_definition)
        except jsonschema.SchemaError as error:
            raise ValueError(f"invalid JSON Schema: {error.message}") from error
        return self


class FieldCitation(StrictModel):
    field_path: str
    document_id: str
    version_id: str
    url: str
    chunk_ordinal: int = Field(ge=0)
    start_offset: int = Field(ge=0)
    end_offset: int = Field(ge=0)
    excerpt: str
    evidence_level: EvidenceLevel
    evidence_score: float = Field(ge=0.0, le=1.0)
    evidence_reasons: list[str]


class StructuredExtractResult(StrictModel):
    data: dict[str, Any]
    citations: list[FieldCitation] = Field(default_factory=list)
    validation_errors: list[str] = Field(default_factory=list)
    extractor_mode: Literal["model", "deterministic"]
    documents_used: list[dict[str, Any]] = Field(default_factory=list)
    missing_required_fields: list[str] = Field(default_factory=list)


class StructuredExtractionService:
    """Extract schema-constrained JSON with chunk-level provenance and E1-E5 ratings."""

    def __init__(
        self,
        acquisition: DocumentAcquisitionService,
        documents: DocumentRepository,
        model_gateway: Any | None = None,
        evaluator: EvidenceEvaluator | None = None,
    ) -> None:
        self.acquisition = acquisition
        self.documents = documents
        self.model_gateway = model_gateway
        self.evaluator = evaluator or EvidenceEvaluator()

    async def extract(self, request: StructuredExtractRequest) -> StructuredExtractResult:
        docs = await self._load_source_documents(request)
        if not docs:
            raise LookupError("no source documents found for structured extraction")

        passages = self._flatten_passages(docs)
        extractor_mode: Literal["model", "deterministic"] = "deterministic"
        data: dict[str, Any] = {}
        model_evidence: dict[str, dict[str, Any]] = {}
        det_matches: dict[str, tuple[dict[str, Any], dict[str, Any], int, int, str]] = {}

        if (
            request.use_model
            and self.model_gateway is not None
            and callable(getattr(self.model_gateway, "extract_json", None))
        ):
            try:
                gateway_passages = [
                    {
                        "passage_index": p["passage_index"],
                        "url": p["url"],
                        "chunk_ordinal": p["chunk_ordinal"],
                        "text": p["text"],
                    }
                    for p in passages[:24]
                ]
                raw_response = await self.model_gateway.extract_json(
                    request.prompt,
                    request.schema_definition,
                    gateway_passages,
                )
                candidate_data = raw_response.get("data")
                if isinstance(candidate_data, dict):
                    data = candidate_data
                    extractor_mode = "model"
                    for ev in raw_response.get("evidence") or []:
                        if isinstance(ev, dict) and isinstance(ev.get("field_path"), str):
                            model_evidence[ev["field_path"]] = ev
            except Exception:
                data = {}
                extractor_mode = "deterministic"

        if extractor_mode == "deterministic":
            data, det_matches = self._extract_deterministic(
                request.schema_definition,
                passages,
            )

        citations = self._ground_citations(
            data,
            passages,
            model_evidence=model_evidence,
            det_matches=det_matches,
        )
        validator = jsonschema.Draft202012Validator(request.schema_definition)
        validation_errors = [
            f"{'.'.join(str(p) for p in err.path) or '<root>'}: {err.message}"
            for err in sorted(validator.iter_errors(data), key=lambda e: list(e.path))
        ]
        missing_required = collect_missing_required(request.schema_definition, data)

        if request.strict_validation and validation_errors:
            raise ValueError("schema validation failed: " + "; ".join(validation_errors))

        return StructuredExtractResult(
            data=data,
            citations=citations,
            validation_errors=validation_errors,
            extractor_mode=extractor_mode,
            documents_used=[
                {
                    "document_id": doc["document_id"],
                    "version_id": doc["version_id"],
                    "url": doc["url"],
                    "acquisition_mode": doc.get("acquisition_mode"),
                    "text_length": len(doc.get("text", "")),
                }
                for doc in docs
            ],
            missing_required_fields=missing_required,
        )

    @staticmethod
    def _flatten_passages(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        passages: list[dict[str, Any]] = []
        for doc in docs:
            chunks = doc.get("chunks") or [
                {
                    "ordinal": 0,
                    "text": doc["text"],
                    "start_offset": 0,
                    "end_offset": len(doc["text"]),
                }
            ]
            for chunk in chunks:
                passages.append(
                    {
                        "passage_index": len(passages),
                        "document_id": doc["document_id"],
                        "version_id": doc["version_id"],
                        "url": doc["url"],
                        "chunk_ordinal": chunk["ordinal"],
                        "start_offset": chunk["start_offset"],
                        "end_offset": chunk["end_offset"],
                        "text": chunk["text"],
                        "_doc": doc,
                        "_chunk": chunk,
                    }
                )
        return passages

    async def _load_source_documents(
        self,
        request: StructuredExtractRequest,
    ) -> list[dict[str, Any]]:
        docs_by_id: dict[str, dict[str, Any]] = {}
        for doc_id in request.document_ids:
            loaded = self.documents.get(doc_id)
            docs_by_id[loaded["document_id"]] = loaded

        if request.research_id is not None:
            evidence_map = self.documents.evidence_for_research(request.research_id)
            for item in evidence_map.values():
                doc_id_str = item["document_id"]
                if doc_id_str not in docs_by_id:
                    docs_by_id[doc_id_str] = self.documents.get(UUID(doc_id_str))

        for url in request.urls:
            acquired = await self.acquisition.fetch(AcquisitionRequest(url=url))
            stored = self.documents.store(acquired, research_id=None, result_id=None)
            doc_id_str = str(stored.document_id)
            if doc_id_str not in docs_by_id:
                docs_by_id[doc_id_str] = self.documents.get(stored.document_id)

        return list(docs_by_id.values())

    def _extract_deterministic(
        self,
        schema: dict[str, Any],
        passages: list[dict[str, Any]],
        prefix: str = "",
    ) -> tuple[
        dict[str, Any],
        dict[str, tuple[dict[str, Any], dict[str, Any], int, int, str]],
    ]:
        data: dict[str, Any] = {}
        matches: dict[str, tuple[dict[str, Any], dict[str, Any], int, int, str]] = {}
        properties = schema.get("properties") or {}
        for field_name, field_schema in properties.items():
            if not isinstance(field_schema, dict):
                continue
            path = f"{prefix}.{field_name}" if prefix else field_name
            if field_schema.get("type") == "object" and isinstance(
                field_schema.get("properties"), dict
            ):
                nested_data, nested_matches = self._extract_deterministic(
                    field_schema, passages, prefix=path
                )
                if nested_data:
                    data[field_name] = nested_data
                    matches.update(nested_matches)
                continue

            for passage in passages:
                found = match_field_in_chunk(field_name, field_schema, passage["text"])
                if found is not None:
                    value, local_start, local_end, excerpt = found
                    data[field_name] = value
                    matches[path] = (
                        passage["_doc"],
                        passage["_chunk"],
                        local_start,
                        local_end,
                        excerpt,
                    )
                    break
        return data, matches

    def _ground_citations(
        self,
        data: dict[str, Any],
        passages: list[dict[str, Any]],
        *,
        model_evidence: dict[str, dict[str, Any]],
        det_matches: dict[str, tuple[dict[str, Any], dict[str, Any], int, int, str]],
    ) -> list[FieldCitation]:
        citations: list[FieldCitation] = []
        for field_path, value in flatten_leaf_values(data):
            if field_path in det_matches:
                doc, chunk, local_start, local_end, excerpt = det_matches[field_path]
                citations.append(
                    self._build_citation(field_path, doc, chunk, local_start, local_end, excerpt)
                )
                continue

            grounded = ground_model_field(
                field_path,
                value,
                passages,
                model_evidence.get(field_path),
            )
            if grounded is not None:
                doc, chunk, local_start, local_end, excerpt = grounded
                citations.append(
                    self._build_citation(field_path, doc, chunk, local_start, local_end, excerpt)
                )
        return citations

    def _build_citation(
        self,
        field_path: str,
        doc: dict[str, Any],
        chunk: dict[str, Any],
        local_start: int,
        local_end: int,
        excerpt: str,
    ) -> FieldCitation:
        url = doc["url"]
        source_id, result_type = infer_source_and_type(url, doc.get("metadata") or {})
        assessment = self.evaluator.evaluate(
            EvidenceItem(
                source_id=source_id,
                result_type=result_type,
                url=url,
                content_length=len(doc.get("text", "")),
            )
        )
        base_offset = int(chunk.get("start_offset", 0))
        return FieldCitation(
            field_path=field_path,
            document_id=doc["document_id"],
            version_id=doc["version_id"],
            url=url,
            chunk_ordinal=int(chunk.get("ordinal", 0)),
            start_offset=base_offset + max(0, local_start),
            end_offset=base_offset + max(local_start, local_end),
            excerpt=excerpt[:400],
            evidence_level=assessment.level,
            evidence_score=assessment.score,
            evidence_reasons=assessment.reasons,
        )
