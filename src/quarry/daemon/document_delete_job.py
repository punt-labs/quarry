"""Delete indexed documents on the daemon's serialized ingest queue."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from quarry.daemon.job_lifecycle import JobLifecycle
from quarry.daemon.settlement import Settlement
from quarry.daemon.store_run import StoreRun
from quarry.daemon.terminal import Terminal
from quarry.sync_registry import SyncRegistry

if TYPE_CHECKING:
    from quarry.config import Settings
    from quarry.daemon.context import DaemonContext
    from quarry.daemon.job_spool import SpoolRecord
    from quarry.daemon.task_state import TaskState
    from quarry.db import Database


@dataclass(frozen=True, slots=True)
class DocumentDeleteJob:
    """Drop one or more documents' chunks and registry rows (same worker as insert).

    Riding the same per-``(database, collection)`` worker as the inserts means a
    delete can never interleave — or, for a deregister purge, be *resurrected*
    by — an insert for the same collection: it runs FIFO behind every admitted
    index/scan job, so a queued ``FileIndexJob`` for a just-removed collection
    re-inserts *before* this purge deletes, never after (the single-writer
    invariant a direct out-of-queue purge would violate).  ``documents`` carries
    one name for a live delete event, or the whole removed set for a deregister
    purge — one job, one admission slot, not one per document.
    """

    database: Database
    settings: Settings
    collection: str
    documents: tuple[str, ...]

    async def run(self, ctx: DaemonContext, state: TaskState) -> None:
        """Delete every document's chunks + registry rows off-thread."""
        del ctx
        with Terminal.for_job(state).recording():
            store = StoreRun.start(self, state, self._delete, self._settlement)
            JobLifecycle(state).settle(await store.wait())

    def spool_record(self) -> SpoolRecord | None:
        """Return ``None``: a delete has no content to recover."""
        return None

    def _settlement(self, deleted: int) -> Settlement:
        """Return the settlement of a delete that removed *deleted* chunks."""
        return Settlement.done({"documents": len(self.documents), "deleted": deleted})

    def _delete(self) -> int:
        """Delete chunks for every document, then their registry rows, in one txn."""
        deleted = sum(
            self.database.store.delete_document(name, collection=self.collection)
            for name in self.documents
        )
        wanted = set(self.documents)
        conn = SyncRegistry(self.settings.registry_path)
        try:
            for rec in conn.files.list_files(self.collection):
                if rec.document_name in wanted:
                    conn.files.delete_file(rec.path, commit=False)
            conn.commit()
        finally:
            conn.close()
        return deleted
