from __future__ import annotations

import os
import shutil
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

from sqlalchemy import delete, exists, select, text

from omnisearch.storage.database import Database
from omnisearch.storage.tables import (
    DocumentVersionRow,
    ProviderAttemptRow,
    QueryVariantRow,
    ResearchTaskRow,
    ResultDocumentRow,
    SubQuestionRow,
)


def _resolve_file_uri(uri: str | None) -> str | None:
    if not uri or not uri.startswith("file:"):
        return None
    parsed = urlsplit(uri)
    netloc = "" if parsed.netloc in {"", "localhost"} else f"//{parsed.netloc}"
    raw_path = url2pathname(f"{netloc}{parsed.path}")
    if not raw_path:
        return None
    try:
        return os.path.normcase(str(Path(raw_path).resolve()))
    except OSError:
        return None


def _remove_dir_if_stale(path: Path) -> bool:
    shutil.rmtree(path, ignore_errors=True)
    return not path.exists()


class RuntimeMaintenanceService:
    """Bounded periodic GC for DB bloat, logs, orphan objects, and stale browser profiles."""

    def __init__(
        self,
        database: Database,
        chrome_user_data_dir: Path,
        *,
        runtime_dir: Path | None = None,
        object_store_path: Path | None = None,
    ) -> None:
        self.database = database
        self.chrome_user_data_dir = Path(chrome_user_data_dir)
        self.runtime_dir = Path(runtime_dir) if runtime_dir is not None else None
        self.object_store_path = Path(object_store_path) if object_store_path is not None else None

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
        max_profiles_per_source: int = 8,
        max_acquisition_profiles: int = 16,
    ) -> int:
        if not self.chrome_user_data_dir.is_dir():
            return 0
        cutoff_epoch = (datetime.now(UTC) - timedelta(hours=older_than_hours)).timestamp()
        resolved_active = {
            path.expanduser().resolve() for path in (active_profile_dirs or set())
        }
        removed = 0
        for source_dir in self.chrome_user_data_dir.iterdir():
            if not source_dir.is_dir() or source_dir.name == "default":
                continue
            cap = (
                max_acquisition_profiles
                if source_dir.name == "acquisition"
                else max_profiles_per_source
            )
            surviving: list[tuple[float, Path]] = []
            for profile_dir in source_dir.iterdir():
                if not profile_dir.is_dir() or profile_dir.name == "default":
                    continue
                resolved = profile_dir.expanduser().resolve()
                is_active = resolved in resolved_active
                try:
                    mtime = profile_dir.stat().st_mtime
                except OSError:
                    continue
                if not is_active and mtime < cutoff_epoch:
                    if _remove_dir_if_stale(profile_dir):
                        removed += 1
                    continue
                surviving.append((mtime, profile_dir))
            surviving.sort(key=lambda item: item[0], reverse=True)
            for _mtime, overflow_dir in surviving[max(0, cap) :]:
                if overflow_dir.expanduser().resolve() in resolved_active:
                    continue
                if _remove_dir_if_stale(overflow_dir):
                    removed += 1
            with suppress(OSError):
                source_dir.rmdir()
        return removed

    def cleanup_runtime_logs_and_temp(
        self,
        *,
        max_archive_files: int = 60,
        max_archive_age_days: int = 14,
    ) -> int:
        if self.runtime_dir is None:
            return 0
        removed = 0
        now_epoch = datetime.now(UTC).timestamp()
        archive_dir = self.runtime_dir / "logs" / "archive"
        if archive_dir.is_dir():
            archive_cutoff = now_epoch - max_archive_age_days * 86_400
            kept: list[tuple[float, Path]] = []
            for log_file in archive_dir.glob("*.log"):
                if not log_file.is_file():
                    continue
                try:
                    mtime = log_file.stat().st_mtime
                except OSError:
                    continue
                if mtime < archive_cutoff:
                    with suppress(OSError):
                        log_file.unlink()
                        removed += 1
                    continue
                kept.append((mtime, log_file))
            kept.sort(key=lambda item: item[0], reverse=True)
            for _mtime, stale_log in kept[max(0, max_archive_files) :]:
                with suppress(OSError):
                    stale_log.unlink()
                    removed += 1
        processes_dir = self.runtime_dir / "processes"
        if processes_dir.is_dir():
            temp_cutoff = now_epoch - 3600
            for tmp_file in processes_dir.glob("*.tmp"):
                if not tmp_file.is_file():
                    continue
                try:
                    if tmp_file.stat().st_mtime < temp_cutoff:
                        tmp_file.unlink()
                        removed += 1
                except OSError:
                    continue
        return removed

    def compact_sqlite_storage(self) -> int:
        compacted = 0
        is_sqlite = self.database.engine.dialect.name == "sqlite"
        with self.database.session_factory.begin() as session:
            result = session.execute(
                text(
                    "UPDATE document_chunks SET text = '' "
                    "WHERE text != '' AND version_id IN ("
                    "SELECT id FROM document_versions "
                    "WHERE text IS NOT NULL AND text != '')"
                )
            )
            compacted = int(result.rowcount or 0)
            if is_sqlite:
                adapters_kept = False
                for table_name in ("source_adapters", "search_sources"):
                    if table_name == "search_sources" and adapters_kept:
                        continue
                    exists_row = session.scalar(
                        text(
                            "SELECT name FROM sqlite_master "
                            "WHERE type = 'table' AND name = :name"
                        ),
                        {"name": table_name},
                    )
                    if exists_row is None:
                        continue
                    row_count = int(
                        session.scalar(text(f'SELECT COUNT(*) FROM "{table_name}"')) or 0
                    )
                    if row_count == 0:
                        session.execute(text(f'DROP TABLE IF EXISTS "{table_name}"'))
                    elif table_name == "source_adapters":
                        adapters_kept = True
        if is_sqlite:
            with self.database.engine.connect() as conn:
                conn.execute(text("PRAGMA wal_checkpoint(PASSIVE)"))
        return compacted

    def cleanup_orphan_objects(self) -> int:
        if self.object_store_path is None:
            return 0
        docs_root = self.object_store_path / "documents"
        if not docs_root.is_dir():
            return 0
        with self.database.session_factory() as session:
            uris = session.scalars(
                select(DocumentVersionRow.object_uri).where(
                    DocumentVersionRow.object_uri.is_not(None)
                )
            ).all()
        referenced = {
            resolved
            for uri in uris
            if (resolved := _resolve_file_uri(uri)) is not None
        }
        removed = 0
        for file_path in list(docs_root.rglob("*.md")):
            if not file_path.is_file():
                continue
            try:
                normalized = os.path.normcase(str(file_path.resolve()))
            except OSError:
                continue
            if normalized in referenced:
                continue
            with suppress(OSError):
                file_path.unlink()
                removed += 1
        for directory in sorted(
            (entry for entry in docs_root.rglob("*") if entry.is_dir()),
            key=lambda item: len(item.parts),
            reverse=True,
        ):
            with suppress(OSError):
                directory.rmdir()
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
            "runtime_logs_and_temp_cleaned": self.cleanup_runtime_logs_and_temp(),
            "sqlite_chunks_compacted": self.compact_sqlite_storage(),
            "orphan_objects_removed": self.cleanup_orphan_objects(),
        }
