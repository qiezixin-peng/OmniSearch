import pytest
from sqlalchemy import select

from omnisearch.services.acquisition import AcquiredDocument
from omnisearch.storage.database import Database
from omnisearch.storage.documents import DocumentRepository
from omnisearch.storage.objects import LocalObjectStore
from omnisearch.storage.tables import DocumentChunkRow, DocumentVersionRow


def test_versions_and_chunks_acquired_documents(tmp_path) -> None:
    database = Database(f"sqlite:///{(tmp_path / 'documents.db').as_posix()}")
    database.create_schema()
    repository = DocumentRepository(
        database,
        chunk_size=20,
        overlap=5,
        object_store=LocalObjectStore(tmp_path / "objects"),
    )
    document = AcquiredDocument(
        url="https://example.com/article",
        final_url="https://example.com/article",
        content_type="text/html",
        acquisition_mode="http",
        text="A technical document with enough content to produce several overlapping chunks.",
    )

    first = repository.store(document)
    second = repository.store(document)

    assert first.chunks > 1
    assert first.object_uri is not None
    assert second.document_id == first.document_id
    assert second.version_id == first.version_id
    assert second.reused_version is True
    with database.session_factory() as session:
        chunk_rows = session.scalars(
            select(DocumentChunkRow).where(DocumentChunkRow.version_id == str(first.version_id))
        ).all()
        assert chunk_rows
        assert all(row.text == "" for row in chunk_rows)
    restored = repository.get(first.document_id)
    assert restored["text"] == document.text
    assert restored["object_uri"].startswith("file:")
    assert len(restored["chunks"]) == first.chunks
    assert all(
        chunk["text"] == document.text[chunk["start_offset"] : chunk["end_offset"]]
        for chunk in restored["chunks"]
    )
    matches = repository.search_chunks("technical overlapping", limit=5)
    assert matches
    assert matches[0]["document_id"] == str(first.document_id)
    assert {"technical", "overlapping"} <= {
        term for match in matches for term in match["matched_terms"]
    }
    assert all(match["matched_terms"] for match in matches)
    only_overlapping = repository.search_chunks("overlapping", limit=5)
    assert len(only_overlapping) == 1
    assert only_overlapping[0]["matched_terms"] == ["overlapping"]

    with pytest.raises(ValueError, match="searchable term"):
        repository.search_chunks("!")
    database.engine.dispose()


def test_store_rollback_leaves_no_orphan_object_files(tmp_path) -> None:
    database = Database(f"sqlite:///{(tmp_path / 'rollback.db').as_posix()}")
    database.create_schema()
    objects_dir = tmp_path / "objects"
    repository = DocumentRepository(database, object_store=LocalObjectStore(objects_dir))
    bad_doc = AcquiredDocument(
        url="https://example.com/bad",
        final_url="https://example.com/bad",
        content_type="text/html",
        acquisition_mode="http",
        text="Valid text but broken research_id foreign key.",
    )
    from uuid import uuid4

    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        repository.store(bad_doc, research_id=uuid4(), result_id=uuid4())
    assert list(objects_dir.rglob("*.md")) == []

    # Simulate commit failure AFTER put_text writes a local file and verify cleanup.
    from sqlalchemy import event

    def _boom_commit(_conn) -> None:
        raise RuntimeError("commit exploded")

    event.listen(database.engine, "commit", _boom_commit)
    try:
        with pytest.raises(RuntimeError, match="commit exploded"):
            repository.store(
                AcquiredDocument(
                    url="https://example.com/commit-fail",
                    final_url="https://example.com/commit-fail",
                    content_type="text/html",
                    acquisition_mode="http",
                    text="Text written to object store before commit explodes.",
                )
            )
    finally:
        event.remove(database.engine, "commit", _boom_commit)
    assert list(objects_dir.rglob("*.md")) == []

    with database.session_factory() as session:
        assert session.scalars(select(DocumentVersionRow)).all() == []
    database.engine.dispose()


def test_search_chunks_handles_large_chunk_count_and_legacy_rows(tmp_path) -> None:
    database = Database(f"sqlite:///{(tmp_path / 'large_search.db').as_posix()}")
    database.create_schema()
    repository = DocumentRepository(database, chunk_size=20, overlap=0)

    head_chunks = "alpha beta          " * 1510
    tail_chunk = "alpha uniquetag     "
    stored = repository.store(
        AcquiredDocument(
            url="https://example.com/large",
            final_url="https://example.com/large",
            content_type="text/plain",
            acquisition_mode="http",
            text=head_chunks + tail_chunk,
        )
    )
    assert stored.chunks > 1505

    hits = repository.search_chunks("alpha uniquetag", limit=5)
    assert hits and any("uniquetag" in h["text"] and h["ordinal"] >= 1505 for h in hits)
    exact_hits = repository.search_chunks("uniquetag", limit=5)
    assert len(exact_hits) == 1
    assert exact_hits[0]["ordinal"] >= 1505

    # Simulate legacy row: empty DocumentVersionRow.text with DocumentChunkRow.text populated.
    from datetime import UTC, datetime
    from uuid import uuid4

    legacy_version_id = str(uuid4())
    with database.session_factory.begin() as session:
        version_row = session.scalar(select(DocumentVersionRow))
        assert version_row is not None
        legacy_version = DocumentVersionRow(
            id=legacy_version_id,
            document_id=version_row.document_id,
            content_hash="legacy-hash",
            final_url=version_row.final_url,
            content_type="text/plain",
            acquisition_mode="http",
            text="",
            metadata_json={},
            fetched_at=datetime.now(UTC),
        )
        session.add(legacy_version)
        session.flush()
        session.add(
            DocumentChunkRow(
                id=str(uuid4()),
                version_id=legacy_version_id,
                ordinal=0,
                start_offset=0,
                end_offset=31,
                text="legacy chunk body specialtoken!",
            )
        )

    legacy_hits = repository.search_chunks("specialtoken", limit=5)
    assert len(legacy_hits) == 1
    assert legacy_hits[0]["text"] == "legacy chunk body specialtoken!"
    database.engine.dispose()
