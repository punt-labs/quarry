"""Directory sync: discover files, compute delta, ingest new/changed, delete removed."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from quarry.db import ChunkStore
from quarry.ingestion.pipeline import SUPPORTED_EXTENSIONS
from quarry.sync_delete_reconciler import DeleteReconciler
from quarry.sync_ingest import CollectionIngestor
from quarry.sync_mutations import (
    SyncContext,
    SyncMutations,
    SyncResult,
)
from quarry.sync_planner import SyncPlanner

if TYPE_CHECKING:
    from quarry.config import Settings
    from quarry.sync_planner import SyncPlan
    from quarry.sync_registry import SyncRegistry
    from quarry.types import LanceDB

logger = logging.getLogger(__name__)


def sync_collection(
    directory: Path,
    collection: str,
    db: LanceDB,
    settings: Settings,
    conn: SyncRegistry,
    *,
    max_workers: int = 1,
    progress_callback: Callable[[str], None] | None = None,
    permits: Callable[[Path], bool] | None = None,
) -> SyncResult:
    """Sync a single registered directory with LanceDB.

    Computes the delta, removes deleted files, refreshes touched-but-unchanged
    files, then ingests new/changed/partial files through bounded progressive
    commit (DES-034): each flush writes a batch to LanceDB and commits one
    registry transaction, so a crash loses at most one in-flight window and the
    collection is searchable as it fills.

    Catches OSError, ValueError, RuntimeError, and TimeoutError for individual
    file ingest/delete failures so sync continues when one fails.
    """

    def _progress(msg: str) -> None:
        logger.info(msg)
        if progress_callback is not None:
            progress_callback(msg)

    t_sync_start = time.perf_counter()
    resolved = directory.resolve()
    ctx = SyncContext(collection, resolved, db, conn, _progress)

    t0 = time.perf_counter()
    plan = SyncPlanner(resolved, collection, conn, SUPPORTED_EXTENSIONS).compute(
        permits=permits
    )
    logger.info(
        "sync: [%s] plan computed in %.2fs", collection, time.perf_counter() - t0
    )
    to_delete = _planned_deletions(ctx, plan, permits)
    _progress(
        f"[{collection}] {len(plan.to_ingest)} to ingest, "
        f"{len(plan.to_refresh)} to refresh, "
        f"{len(to_delete)} to delete, {plan.unchanged} unchanged"
    )

    deleted, failed, errors = SyncMutations.delete_documents(to_delete, ctx)
    refreshed, ref_failed, ref_errors = SyncMutations.refresh_files(
        plan.to_refresh, ctx
    )
    failed += ref_failed
    errors.extend(ref_errors)

    ingested = 0
    if plan.to_ingest:
        ingestor = CollectionIngestor(
            ChunkStore(db),
            conn,
            settings,
            collection=collection,
            resolved=resolved,
            max_workers=max_workers,
            progress=_progress,
        )
        ingested, ing_failed, ing_errors = ingestor.run(plan.to_ingest)
        failed += ing_failed
        errors.extend(ing_errors)

    logger.info(
        "sync: [%s] completed in %.2fs"
        " (%d ingested, %d refreshed, %d deleted, %d skipped, %d failed)",
        collection,
        time.perf_counter() - t_sync_start,
        ingested,
        refreshed,
        deleted,
        plan.unchanged,
        failed,
    )
    return SyncResult(
        collection=collection,
        ingested=ingested,
        refreshed=refreshed,
        deleted=deleted,
        skipped=plan.unchanged,
        failed=failed,
        errors=errors,
    )


def _planned_deletions(
    ctx: SyncContext, plan: SyncPlan, permits: Callable[[Path], bool] | None
) -> list[str]:
    if not plan.deletions_safe:
        return []
    return DeleteReconciler(ctx.db, ctx.collection, root=ctx.resolved).to_delete(
        plan.to_delete, registry_tracked=plan.registry_tracked, permits=permits
    )
