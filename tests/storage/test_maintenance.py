import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select

from omnisearch.storage.database import Database
from omnisearch.storage.maintenance import RuntimeMaintenanceService
from omnisearch.storage.tables import (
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
    acquisition_dir = profiles_root / "acquisition" / "oldcache"
    for directory in (stale_dir, default_dir, active_dir, fresh_dir, acquisition_dir):
        directory.mkdir(parents=True)

    old_epoch = (now - timedelta(hours=96)).timestamp()
    for directory in (stale_dir, default_dir, active_dir, acquisition_dir):
        os.utime(directory, (old_epoch, old_epoch))

    service = RuntimeMaintenanceService(database, profiles_root)
    summary = service.run_once(
        draft_older_than_hours=24.0,
        attempt_keep_days=30,
        profile_older_than_hours=72.0,
        active_profile_dirs={active_dir},
    )

    assert summary == {
        "orphan_drafts_removed": 1,
        "provider_attempts_pruned": 1,
        "chrome_profiles_removed": 1,
    }
    with database.session_factory() as session:
        remaining_tasks = set(session.scalars(select(ResearchTaskRow.id)).all())
        remaining_attempts = session.scalars(select(ProviderAttemptRow)).all()
    assert remaining_tasks == {recent_draft_id, planned_draft_id, completed_id}
    assert len(remaining_attempts) == 1
    assert not stale_dir.exists()
    assert default_dir.exists()
    assert active_dir.exists()
    assert fresh_dir.exists()
    assert acquisition_dir.exists()
    database.engine.dispose()
