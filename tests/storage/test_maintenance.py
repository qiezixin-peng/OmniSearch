import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from sqlalchemy import inspect, select, text

from omnisearch.services.acquisition import AcquiredDocument
from omnisearch.storage.database import Database
from omnisearch.storage.documents import DocumentRepository
from omnisearch.storage.maintenance import RuntimeMaintenanceService
from omnisearch.storage.objects import LocalObjectStore
from omnisearch.storage.tables import (
    DocumentChunkRow,
    ProviderAttemptRow,
    ResearchEventRow,
    ResearchTaskRow,
    SubQuestionRow,
)


def test_maintenance_prunes_orphan_drafts_old_attempts_and_stale_profiles(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "maintenance.db"
    database = Database(f"sqlite:///{db_path.as_posix()}")
    database.create_schema()
    profiles_root = tmp_path / "chrome-profile"
    runtime_dir = tmp_path / "runtime"
    objects_dir = tmp_path / "objects"

    now = datetime.now(UTC)
    old_ts = now - timedelta(hours=48)
    recent_ts = now - timedelta(hours=1)
    orphan_id = str(uuid4())
    recent_draft_id = str(uuid4())
    planned_draft_id = str(uuid4())
    completed_id = str(uuid4())

    with database.session_factory.begin() as session:
        session.add_all(
            [
                ResearchTaskRow(
                    id=orphan_id,
                    question="orphan old draft",
                    original_language="en",
                    status="draft",
                    budget={},
                    created_at=old_ts,
                    updated_at=old_ts,
                ),
                ResearchTaskRow(
                    id=recent_draft_id,
                    question="recent draft",
                    original_language="en",
                    status="draft",
                    budget={},
                    created_at=recent_ts,
                    updated_at=recent_ts,
                ),
                ResearchTaskRow(
                    id=planned_draft_id,
                    question="draft with subquestion",
                    original_language="en",
                    status="draft",
                    budget={},
                    created_at=old_ts,
                    updated_at=old_ts,
                ),
                ResearchTaskRow(
                    id=completed_id,
                    question="old completed",
                    original_language="en",
                    status="completed",
                    budget={},
                    created_at=old_ts,
                    updated_at=old_ts,
                ),
            ]
        )
        session.add(
            ResearchEventRow(
                id=str(uuid4()),
                research_id=orphan_id,
                event_type="CREATED",
                sequence=1,
                occurred_at=old_ts,
                payload={},
            )
        )
        session.add(
            SubQuestionRow(
                id=str(uuid4()),
                research_id=planned_draft_id,
                ordinal=1,
                objective="keep this draft",
            )
        )
        session.add_all(
            [
                ProviderAttemptRow(
                    id=str(uuid4()),
                    occurred_at=now - timedelta(days=45),
                    source_id="google",
                    adapter_id="google_chrome",
                    channel="browser",
                    outcome="failure",
                    code="TIMEOUT",
                    message="old failure",
                    retryable=True,
                    latency_ms=1000,
                    result_count=0,
                    query_hash="a" * 64,
                    process_id=1,
                ),
                ProviderAttemptRow(
                    id=str(uuid4()),
                    occurred_at=now - timedelta(days=2),
                    source_id="google",
                    adapter_id="google_chrome",
                    channel="browser",
                    outcome="success",
                    code=None,
                    message=None,
                    retryable=False,
                    latency_ms=500,
                    result_count=5,
                    query_hash="b" * 64,
                    process_id=1,
                ),
            ]
        )

    stale_dir = profiles_root / "google" / "stalehash1234"
    default_dir = profiles_root / "google" / "default"
    active_dir = profiles_root / "google" / "activehash9999"
    fresh_dir = profiles_root / "google" / "freshhash5678"
    acquisition_stale = profiles_root / "acquisition" / "oldcache"
    interact_stale = profiles_root / "interact" / "oldsession"
    legacy_chromium_default = profiles_root / "diag123" / "Default"
    for directory in (
        stale_dir,
        default_dir,
        active_dir,
        fresh_dir,
        acquisition_stale,
        interact_stale,
        legacy_chromium_default,
    ):
        directory.mkdir(parents=True)

    old_epoch = (now - timedelta(hours=96)).timestamp()
    for directory in (
        stale_dir,
        default_dir,
        active_dir,
        acquisition_stale,
        interact_stale,
        legacy_chromium_default,
    ):
        os.utime(directory, (old_epoch, old_epoch))

    # Add legacy chunk text + empty legacy tables + orphan object + valid doc + logs/tmp
    docs = DocumentRepository(database, object_store=LocalObjectStore(objects_dir))
    stored = docs.store(
        AcquiredDocument(
            url="https://example.com/kept",
            final_url="https://example.com/kept",
            content_type="text/html",
            acquisition_mode="http",
            text="Substantive document kept in object store and versions table.",
        )
    )
    with database.session_factory.begin() as session:
        chunk_row = session.scalar(
            select(DocumentChunkRow).where(DocumentChunkRow.version_id == str(stored.version_id))
        )
        assert chunk_row is not None
        chunk_row.text = "redundant chunk duplicate"
        session.execute(
            text(
                "CREATE TABLE IF NOT EXISTS search_sources (source_id TEXT PRIMARY KEY)"
            )
        )
        session.execute(
            text(
                "CREATE TABLE IF NOT EXISTS source_adapters (adapter_id TEXT PRIMARY KEY)"
            )
        )

    orphan_md = objects_dir / "documents" / "dead-doc" / "orphan.md"
    orphan_md.parent.mkdir(parents=True, exist_ok=True)
    orphan_md.write_text("orphan", encoding="utf-8")

    archive_dir = runtime_dir / "logs" / "archive"
    archive_dir.mkdir(parents=True)
    old_log = archive_dir / "mcp.old.log"
    old_log.write_text("old log", encoding="utf-8")
    old_log_epoch = (now - timedelta(days=20)).timestamp()
    os.utime(old_log, (old_log_epoch, old_log_epoch))
    fresh_log = archive_dir / "mcp.fresh.log"
    fresh_log.write_text("fresh log", encoding="utf-8")

    proc_dir = runtime_dir / "processes"
    proc_dir.mkdir(parents=True)
    old_tmp = proc_dir / "worker.heartbeat.json.1.tmp"
    old_tmp.write_text("tmp", encoding="utf-8")
    old_tmp_epoch = (now - timedelta(hours=3)).timestamp()
    os.utime(old_tmp, (old_tmp_epoch, old_tmp_epoch))
    fresh_tmp = proc_dir / "worker.heartbeat.json.2.tmp"
    fresh_tmp.write_text("fresh tmp", encoding="utf-8")

    service = RuntimeMaintenanceService(
        database,
        profiles_root,
        runtime_dir=runtime_dir,
        object_store_path=objects_dir,
    )
    summary = service.run_once(
        draft_older_than_hours=24.0,
        attempt_keep_days=30,
        profile_older_than_hours=72.0,
        active_profile_dirs={active_dir},
    )

    assert summary == {
        "orphan_drafts_removed": 1,
        "provider_attempts_pruned": 1,
        "chrome_profiles_removed": 4,
        "runtime_logs_and_temp_cleaned": 2,
        "sqlite_chunks_compacted": 1,
        "orphan_objects_removed": 1,
    }
    with database.session_factory() as session:
        remaining_tasks = set(session.scalars(select(ResearchTaskRow.id)).all())
        remaining_attempts = session.scalars(select(ProviderAttemptRow)).all()
        compacted_chunk = session.scalar(select(DocumentChunkRow))
    assert remaining_tasks == {recent_draft_id, planned_draft_id, completed_id}
    assert len(remaining_attempts) == 1
    assert compacted_chunk is not None and compacted_chunk.text == ""
    table_names = set(inspect(database.engine).get_table_names())
    assert "search_sources" not in table_names
    assert "source_adapters" not in table_names
    assert not stale_dir.exists()
    assert not acquisition_stale.exists()
    assert not interact_stale.exists()
    assert not legacy_chromium_default.exists()
    assert not (profiles_root / "diag123").exists()
    assert default_dir.exists()
    assert active_dir.exists()
    assert fresh_dir.exists()
    assert not old_log.exists()
    assert fresh_log.exists()
    assert not old_tmp.exists()
    assert fresh_tmp.exists()
    assert not orphan_md.exists()
    assert not orphan_md.parent.exists()
    assert docs.get(stored.document_id)["text"].startswith("Substantive document")
    database.engine.dispose()


def test_maintenance_lru_caps_and_nonempty_legacy_table_safety(tmp_path: Path) -> None:
    db_path = tmp_path / "lru.db"
    database = Database(f"sqlite:///{db_path.as_posix()}")
    database.create_schema()
    profiles_root = tmp_path / "profiles"
    runtime_dir = tmp_path / "runtime"
    acq_dir = profiles_root / "acquisition"
    acq_dir.mkdir(parents=True)
    now = datetime.now(UTC).timestamp()

    for idx in range(5):
        p = acq_dir / f"host-{idx}"
        p.mkdir()
        ts = now - (5 - idx) * 60
        os.utime(p, (ts, ts))

    archive_dir = runtime_dir / "logs" / "archive"
    archive_dir.mkdir(parents=True)
    for idx in range(4):
        f = archive_dir / f"run-{idx}.log"
        f.write_text("x", encoding="utf-8")
        ts = now - (4 - idx) * 60
        os.utime(f, (ts, ts))

    with database.session_factory.begin() as session:
        session.execute(text("CREATE TABLE search_sources (source_id TEXT PRIMARY KEY)"))
        session.execute(text("INSERT INTO search_sources(source_id) VALUES ('keep_me')"))

    service = RuntimeMaintenanceService(database, profiles_root, runtime_dir=runtime_dir)
    removed_profiles = service.cleanup_stale_chrome_profiles(
        older_than_hours=720.0,
        max_acquisition_profiles=2,
    )
    removed_logs = service.cleanup_runtime_logs_and_temp(max_archive_files=2)
    service.compact_sqlite_storage()

    assert removed_profiles == 3
    assert sorted(p.name for p in acq_dir.iterdir()) == ["host-3", "host-4"]
    assert removed_logs == 2
    assert sorted(p.name for p in archive_dir.iterdir()) == ["run-2.log", "run-3.log"]
    assert "search_sources" in inspect(database.engine).get_table_names()
    database.engine.dispose()


def _make_dir_reparse(link: Path, target: Path) -> None:
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=True,
            capture_output=True,
        )
    else:
        link.symlink_to(target, target_is_directory=True)


def test_maintenance_protects_nested_patchright_profiles_and_skips_reparse_points(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "patchright_reparse.db"
    database = Database(f"sqlite:///{db_path.as_posix()}")
    database.create_schema()
    profiles_root = tmp_path / "chrome-profile"
    objects_root = tmp_path / "objects"
    docs_root = objects_root / "documents"
    docs_root.mkdir(parents=True)

    now = datetime.now(UTC).timestamp()
    stale_epoch = now - 10 * 86_400

    # Active 3-level Patchright profiles (outer dir is older than cutoff & beyond LRU cap).
    active_google = profiles_root / "google" / "g-active" / "patchright"
    active_google.mkdir(parents=True)
    os.utime(active_google, (stale_epoch, stale_epoch))
    os.utime(active_google.parent, (stale_epoch, stale_epoch))

    fresh_child = profiles_root / "google" / "g-fresh-child" / "patchright"
    fresh_child.mkdir(parents=True)
    os.utime(fresh_child, (now, now))
    os.utime(fresh_child.parent, (stale_epoch, stale_epoch))

    old_lru_victim = profiles_root / "google" / "g-older" / "patchright"
    old_lru_victim.mkdir(parents=True)
    os.utime(old_lru_victim, (now - 120, now - 120))
    os.utime(old_lru_victim.parent, (now - 120, now - 120))

    active_acq = profiles_root / "acquisition" / "a-active" / "patchright"
    active_acq.mkdir(parents=True)
    os.utime(active_acq, (stale_epoch, stale_epoch))
    os.utime(active_acq.parent, (stale_epoch, stale_epoch))

    victim_profile_target = tmp_path / "external_profile_victim"
    victim_profile_target.mkdir()
    victim_profile_file = victim_profile_target / "keep.txt"
    victim_profile_file.write_text("keep", encoding="utf-8")
    junc_profile = profiles_root / "google" / "g-junction"
    _make_dir_reparse(junc_profile, victim_profile_target)

    victim_obj_target = tmp_path / "external_obj_victim"
    victim_obj_target.mkdir()
    victim_obj_file = victim_obj_target / "outside.md"
    victim_obj_file.write_text("do not delete", encoding="utf-8")
    junc_docs = docs_root / "ext-link"
    _make_dir_reparse(junc_docs, victim_obj_target)

    service = RuntimeMaintenanceService(
        database, profiles_root, object_store_path=objects_root
    )
    try:
        removed_profiles = service.cleanup_stale_chrome_profiles(
            older_than_hours=72.0,
            active_profile_dirs={active_google, active_acq},
            max_profiles_per_source=1,
            max_acquisition_profiles=0,
        )
        removed_objects = service.cleanup_orphan_objects()

        assert removed_profiles == 1
        assert active_google.exists()
        assert fresh_child.exists()
        assert active_acq.exists()
        assert not old_lru_victim.parent.exists()
        assert removed_objects == 0
        assert victim_profile_file.exists()
        assert victim_obj_file.exists()
    finally:
        for link in (junc_profile, junc_docs):
            if link.exists():
                if os.name == "nt":
                    link.rmdir()
                else:
                    link.unlink()
        database.engine.dispose()
