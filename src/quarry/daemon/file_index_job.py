"""Index one changed file on the daemon's serialized ingest queue."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from quarry.daemon.job_lifecycle import JobLifecycle
from quarry.daemon.settlement import Settlement
from quarry.daemon.store_run import StoreRun
from quarry.daemon.terminal import Terminal
from quarry.ingestion.file_indexer import SingleFileIndexer
from quarry.sync_registry import SyncRegistry

if TYPE_CHECKING:
    from pathlib import Path

    from quarry.config import Settings
    from quarry.daemon.context import DaemonContext
    from quarry.daemon.job_spool import SpoolRecord
    from quarry.daemon.task_state import TaskState
    from quarry.db import Database
    from quarry.ingestion.file_indexer import FileIndexOutcome


@dataclass(frozen=True, slots=True)
class FileIndexJob:
    """Reindex one changed file through the single-file core.

    ``spool_record`` returns ``None``: the file on disk is the durable artifact
    (like a capture's ``.md``), recoverable by a rescan, so a drain-abort need
    not spool it.
    """

    database: Database
    settings: Settings
    collection: str
    resolved_root: Path
    path: Path

    async def run(self, ctx: DaemonContext, state: TaskState) -> None:
        """Index the file off-thread, recording per-file success or a soft error."""
        del ctx  # this job carries its own database; the queue's ctx is unused
        # Terminal so an UNEXPECTED failure records ``failed`` and never
        # escapes to crash the queue worker (the queue's per-job contract).
        with Terminal.for_job(state).recording():
            store = StoreRun.start(self, state, self._index, self._settlement)
            JobLifecycle(state).settle(await store.wait())

    def spool_record(self) -> SpoolRecord | None:
        """Return ``None``: the file on disk is the recoverable artifact."""
        return None

    @staticmethod
    def _settlement(outcome: FileIndexOutcome) -> Settlement:
        """Return how *outcome* settles the job: its error is its own."""
        if outcome.error is not None:
            return Settlement.failed(outcome.error)
        return Settlement.done(
            {"document": outcome.document_name, "ingested": outcome.ingested}
        )

    def _index(self) -> FileIndexOutcome:
        """Open a thread-bound registry, index the file, then close it."""
        conn = SyncRegistry(self.settings.registry_path)
        try:
            indexer = SingleFileIndexer(
                self.database.store,
                conn,
                self.settings,
                collection=self.collection,
                resolved=self.resolved_root,
            )
            return indexer.index_one(self.path)
        finally:
            conn.close()
