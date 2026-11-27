from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, exists, select

from omnisearch.storage.database import Database
from omnisearch.storage.tables import (
    ProviderAttemptRow,
    QueryVariantRow,
    ResearchTaskRow,
    ResultDocumentRow,
    SubQuestionRow,
)

_PROTECTED_PROFILE_NAMES = frozenset({"default", "acquisition"})


class RuntimeMaintenanceService:
    """Bounded periodic GC for orphaned DB drafts, old attempts, and stale browser profiles."""

    def __init__(self, database: Database, chrome_user_data_dir: Path) -> None:
        self.database = database
        self.chrome_user_data_dir = Path(chrome_user_data_dir)

    def cleanup_orphan_drafts(self, *, older_than_hours: float = 24.0) -> int:
        cutoff = datetime.now(UTC) - timedelta(hours=older_than_hours)
        removed = 0
        with self.database.session_factory.begin() as session:
            has_sub_questions = exists().where(
                SubQuestionRow.research_id == ResearchTaskRow.id
            )
            has_variants = exists().where(
                QueryVariantRow.research_id == ResearchTaskRow.id
            )
            has_result_docs = exists().where(
                ResultDocumentRow.research_id == ResearchTaskRow.id
            )
            rows = session.scalars(
                select(ResearchTaskRow).where(
                    ResearchTaskRow.status == "draft",
                    ResearchTaskRow.updated_at < cutoff,
                    ~has_sub_questions,
                    ~has_variants,
                    ~has_result_docs,
                )
            ).all()
            for row in rows:
                session.delete(row)
                removed += 1
        return removed

    def prune_provider_attempts(self, *, keep_days: int = 30) -> int:
        cutoff = datetime.now(UTC) - timedelta(days=keep_days)
        with self.database.session_factory.begin() as session:
            result = session.execute(
                delete(ProviderAttemptRow).where(ProviderAttemptRow.occurred_at < cutoff)
            )
            return int(result.rowcount or 0)

    def cleanup_stale_chrome_profiles(
        self,
        *,
        older_than_hours: float = 72.0,
        active_profile_dirs: set[Path] | None = None,
    ) -> int:
        if not self.chrome_user_data_dir.is_dir():
            return 0
        cutoff_epoch = (datetime.now(UTC) - timedelta(hours=older_than_hours)).timestamp()
        resolved_active = {
            path.expanduser().resolve() for path in (active_profile_dirs or set())
        }
        removed = 0
        for source_dir in self.chrome_user_data_dir.iterdir():
            if not source_dir.is_dir() or source_dir.name.casefold() in _PROTECTED_PROFILE_NAMES:
                continue
            for profile_dir in source_dir.iterdir():
                if (
                    not profile_dir.is_dir()
                    or profile_dir.name.casefold() in _PROTECTED_PROFILE_NAMES
                ):
                    continue
                resolved = profile_dir.expanduser().resolve()
                if resolved in resolved_active:
                    continue
                try:
                    mtime = profile_dir.stat().st_mtime
                except OSError:
                    continue
                if mtime >= cutoff_epoch:
                    continue
                shutil.rmtree(profile_dir, ignore_errors=True)
                if not profile_dir.exists():
                    removed += 1
        return removed

    def run_once(
        self,
        *,
        draft_older_than_hours: float = 24.0,
        attempt_keep_days: int = 30,
        profile_older_than_hours: float = 72.0,
        active_profile_dirs: set[Path] | None = None,
    ) -> dict[str, int]:
        return {
            "orphan_drafts_removed": self.cleanup_orphan_drafts(
                older_than_hours=draft_older_than_hours
            ),
            "provider_attempts_pruned": self.prune_provider_attempts(
                keep_days=attempt_keep_days
            ),
            "chrome_profiles_removed": self.cleanup_stale_chrome_profiles(
                older_than_hours=profile_older_than_hours,
                active_profile_dirs=active_profile_dirs,
            ),
        }
