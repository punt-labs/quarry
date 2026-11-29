"""Apply a sync plan's refreshes and deletions."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, final

from quarry.db import ChunkStore
from quarry.failure_reason import FailureReason
from quarry.sync_discovery import FileDiscovery
from quarry.sync_file_store import FileRecord

if TYPE_CHECKING:
    from quarry.sync_registry import SyncRegistry
    from quarry.types import LanceDB

logger = logging.getLogger("quarry.sync")


@dataclass(frozen=True, slots=True)
class SyncContext:
    """Shared handles a single-collection sync threads through its helpers."""

    collection: str
    resolved: Path
    db: LanceDB
    conn: SyncRegistry
    progress: Callable[[str], None]


@dataclass(frozen=True, slots=True)
class SyncResult:
    """Summarize a collection's ingest, refresh, delete, skip, and failure counts."""

    collection: str
    ingested: int
    refreshed: int
    deleted: int
    skipped: int
    failed: int
    errors: list[str] = field(default_factory=list)


@final
class SyncMutations:
    """Apply planned mutations to the collection and its registry."""

    __slots__ = ()

    @staticmethod
    def refresh_files(
        plan_to_refresh: list[tuple[Path, str]],
        ctx: SyncContext,
    ) -> tuple[int, int, list[str]]:
        """Update registry rows for files whose content hash still matches.

        No LanceDB work, no re-embedding — just a fresh ``(mtime, size,
        content_hash, ingested_at)`` for each row, committed as one unit. Re-hashes
        the file at refresh time to guard against TOCTOU: if the file changed since
        the plan was computed, the refresh is skipped so the next sync detects it.
        """
        refreshed = 0
        errors: list[str] = []
        for fp, plan_hash in plan_to_refresh:
            document_name = str(fp.relative_to(ctx.resolved))
            try:
                stat = fp.stat()
                current_hash = FileDiscovery.content_hash(fp)
                if current_hash != plan_hash:
                    logger.info("File changed since plan, skipping refresh: %s", fp)
                    continue
                ctx.conn.files.upsert_file(
                    FileRecord(
                        path=str(fp),
                        collection=ctx.collection,
                        document_name=document_name,
                        mtime=stat.st_mtime,
                        size=stat.st_size,
                        ingested_at=datetime.now(UTC).isoformat(),
                        content_hash=current_hash,
                    ),
                    commit=False,
                )
                refreshed += 1
                ctx.progress(f"[{ctx.collection}] Refreshed {document_name}")
            except OSError as exc:
                errors.append(FailureReason.line(document_name, exc))
                logger.warning("Refresh failed for %s: %s", fp, exc)
        ctx.conn.commit()
        return refreshed, len(errors), errors

    @staticmethod
    def delete_documents(
        plan_to_delete: list[str],
        ctx: SyncContext,
    ) -> tuple[int, int, list[str]]:
        """Delete documents from a sync plan, returning (deleted, failed, errors).

        Each deletion is a Lance delete plus a registry-row delete; the whole batch
        commits as one unit (idempotent — deleting an absent doc is a no-op).
        """
        t_delete_start = time.perf_counter()
        files_by_document_name: dict[str, list[FileRecord]] = {}
        for rec in ctx.conn.files.list_files(ctx.collection):
            files_by_document_name.setdefault(rec.document_name, []).append(rec)

        deleted = 0
        errors: list[str] = []
        for document_name in plan_to_delete:
            try:
                ChunkStore(ctx.db).delete_document(
                    document_name, collection=ctx.collection, count=False
                )
                for rec in files_by_document_name.get(document_name, []):
                    ctx.conn.files.delete_file(rec.path, commit=False)
                deleted += 1
                ctx.progress(f"[{ctx.collection}] Deleted {document_name}")
            except FailureReason.RECOVERABLE as exc:
                errors.append(FailureReason.line(document_name, exc))
                logger.exception("Delete failed for %s", document_name)
                ctx.progress(f"[{ctx.collection}] Failed to delete {document_name}")
        ctx.conn.commit()
        if plan_to_delete:
            logger.info(
                "sync: [%s] deleted %d documents in %.2fs",
                ctx.collection,
                deleted,
                time.perf_counter() - t_delete_start,
            )
        return deleted, len(errors), errors
