"""Run a bulk collection scan on the daemon ingest queue."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from quarry.daemon.job_lifecycle import JobLifecycle
from quarry.daemon.settlement import Settlement
from quarry.daemon.store_run import StoreRun
from quarry.daemon.terminal import Terminal
from quarry.daemon.watch_activation import WatchActivation
from quarry.sync import sync_collection
from quarry.sync_registry import SyncRegistry

if TYPE_CHECKING:
    from pathlib import Path

    from quarry.config import Settings
    from quarry.daemon.context import DaemonContext
    from quarry.daemon.job_spool import SpoolRecord
    from quarry.daemon.task_state import TaskState
    from quarry.db import Database
    from quarry.sync import SyncResult


@dataclass(frozen=True, slots=True)
class CollectionSyncJob:
    """A bulk scan of one collection — the unchanged ``CollectionIngestor``.

    Used for the initial index on start, an explicit full ``quarry sync``, and a
    fs-event burst above ``watch_bulk_threshold``.  One job per
    collection, not one per file, so the depth-32 admission bound and the
    fragment budget both hold.  The FTS rebuild is deferred to a following
    ``CollectionFinalizeJob`` (post-quiescence coalescing).
    """

    database: Database
    settings: Settings
    collection: str
    resolved_root: Path
    automatic: bool = False

    async def run(self, ctx: DaemonContext, state: TaskState) -> None:
        """Run the bulk collection sync off-thread, recording its counts."""
        del ctx
        with Terminal.for_job(state).recording():
            store = StoreRun.start(self, state, self._sync, self._settlement)
            JobLifecycle(state).settle(await store.wait())

    def spool_record(self) -> SpoolRecord | None:
        """Return ``None``: a bulk scan reconciles from disk, nothing to spool."""
        return None

    @staticmethod
    def _settlement(result: SyncResult) -> Settlement:
        """Return the settlement of a bulk sync that counted *result*."""
        return Settlement.done(
            {
                "collection": result.collection,
                "ingested": result.ingested,
                "refreshed": result.refreshed,
                "deleted": result.deleted,
                "skipped": result.skipped,
                "failed": result.failed,
                "errors": list(result.errors),
            }
        )

    def _sync(self) -> SyncResult:
        """Open a thread-bound registry, run the bulk sync, then close it."""
        conn = SyncRegistry(self.settings.registry_path)
        try:
            return sync_collection(
                self.resolved_root,
                self.collection,
                self.database.db,
                self.settings,
                conn,
                permits=WatchActivation(self.resolved_root).permits
                if self.automatic
                else None,
            )
        finally:
            conn.close()
