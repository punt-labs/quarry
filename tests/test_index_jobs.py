"""Tests for the watch loop's index jobs and the SingleFileIndexer core (DES-045).

A real (tmp) LanceDB + registry exercise the jobs end-to-end with a hermetic
embedder (no ONNX).  Covers the DES-034 single-file core, the three job shapes'
task-state contracts, and bug-class 1 (a file that vanished between the fs-event
and the run is a graceful per-file error, never a crash).
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import closing
from pathlib import Path
from typing import cast

import pytest

from quarry.config import Settings
from quarry.daemon.context import DaemonContext
from quarry.daemon.index_jobs import CollectionSyncJob, DocumentDeleteJob, FileIndexJob
from quarry.daemon.ingest_queue import IngestQueue
from quarry.daemon.registration_decision import RegistrationDecision
from quarry.daemon.registration_lifecycle import RegistrationLifecycle
from quarry.daemon.route_key import RouteKey
from quarry.daemon.task_state import TaskState
from quarry.db import Database
from quarry.ingestion.file_indexer import SingleFileIndexer
from quarry.sync_registry import SyncRegistry
from tests.fakes import FakeEmbeddingBackend, patched_embedder

_DIM = 768


def _fixture(tmp_path: Path) -> tuple[Database, Settings, Path]:
    """Build a registered tmp database and its watched root."""
    base = tmp_path / "data" / "testdb"
    (base / "lancedb").mkdir(parents=True)
    root = tmp_path / "proj"
    root.mkdir()
    settings = Settings.load().resolve_db_paths(None)
    settings = settings.model_copy(
        update={
            "lancedb_path": base / "lancedb",
            "registry_path": base / "registry.db",
        }
    )
    conn = SyncRegistry(settings.registry_path)
    try:
        conn.register_directory(root.resolve(), "col")
    finally:
        conn.close()
    return Database.connect(base / "lancedb"), settings, root.resolve()


def _docs(db: Database) -> set[str]:
    return {d["document_name"] for d in db.catalog.list_documents()}


def _dummy_ctx() -> DaemonContext:
    return cast("DaemonContext", object())


def test_single_file_indexer_indexes_a_file(tmp_path: Path) -> None:
    """index_one ingests a file's chunks and reports them, no error."""
    db, settings, root = _fixture(tmp_path)
    (root / "a.md").write_text("# Title\n\nsome indexable body text here")
    conn = SyncRegistry(settings.registry_path)
    try:
        outcome = SingleFileIndexer(
            db.store, conn, settings, collection="col", resolved=root
        ).index_one(root / "a.md")
    finally:
        conn.close()
    assert outcome.error is None
    assert outcome.ingested >= 1
    assert "a.md" in _docs(db)


def test_index_one_missing_file_is_graceful(tmp_path: Path) -> None:
    """A file that vanished before the run is a soft error, never a crash (class 1)."""
    db, settings, root = _fixture(tmp_path)
    conn = SyncRegistry(settings.registry_path)
    try:
        outcome = SingleFileIndexer(
            db.store, conn, settings, collection="col", resolved=root
        ).index_one(root / "never_existed.md")
    finally:
        conn.close()
    assert outcome.error is not None
    assert outcome.ingested == 0
    assert outcome.error == "never_existed.md: internal error: FileNotFoundError"


def test_index_one_mid_stream_error_is_graceful(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recoverable error mid-stream is a soft failure outcome, never a raise."""
    db, settings, root = _fixture(tmp_path)
    (root / "d.md").write_text("body text that would index")

    def _boom(_self: object, _chunks: object, *, start_index: int = 0) -> object:
        del start_index
        msg = "stream boom"
        raise OSError(msg)

    monkeypatch.setattr(
        "quarry.ingestion.streaming.DocumentStreamer.stream_batches", _boom
    )
    conn = SyncRegistry(settings.registry_path)
    try:
        outcome = SingleFileIndexer(
            db.store, conn, settings, collection="col", resolved=root
        ).index_one(root / "d.md")
    finally:
        conn.close()
    assert outcome.error is not None
    assert outcome.error.endswith(": internal error: OSError")
    assert "stream boom" not in outcome.error


def test_file_index_job_run_completes(tmp_path: Path) -> None:
    """FileIndexJob.run indexes off-thread and records completion + count."""
    db, settings, root = _fixture(tmp_path)
    (root / "b.md").write_text("chunk one body\n\nchunk two body")
    state = TaskState(task_id="idx", kind="index")
    job = FileIndexJob(db, settings, "col", root, root / "b.md")
    asyncio.run(job.run(_dummy_ctx(), state))
    assert state.status == "completed"
    assert state.results["document"] == "b.md"
    assert cast("int", state.results["ingested"]) >= 1


def test_document_delete_job_removes_chunks_and_rows(tmp_path: Path) -> None:
    """DocumentDeleteJob drops a document's chunks and its registry rows."""
    db, settings, root = _fixture(tmp_path)
    (root / "c.md").write_text("deletable body text")
    conn = SyncRegistry(settings.registry_path)
    try:
        SingleFileIndexer(
            db.store, conn, settings, collection="col", resolved=root
        ).index_one(root / "c.md")
    finally:
        conn.close()
    assert "c.md" in _docs(db)

    state = TaskState(task_id="del", kind="delete")
    job = DocumentDeleteJob(db, settings, "col", ("c.md",))
    asyncio.run(job.run(_dummy_ctx(), state))
    assert state.status == "completed"
    assert "c.md" not in _docs(db)
    conn = SyncRegistry(settings.registry_path)
    try:
        assert all(rec.document_name != "c.md" for rec in conn.files.list_files("col"))
    finally:
        conn.close()


def test_collection_sync_job_bulk_indexes_all_files(tmp_path: Path) -> None:
    """CollectionSyncJob runs the bulk DES-034 scan over every file in the tree."""
    db, settings, root = _fixture(tmp_path)
    (root / "one.md").write_text("first document body")
    (root / "two.md").write_text("second document body")
    state = TaskState(task_id="scan", kind="sync")
    job = CollectionSyncJob(db, settings, "col", root)
    asyncio.run(job.run(_dummy_ctx(), state))
    assert state.status == "completed"
    assert state.results["ingested"] == 2
    assert _docs(db) == {"one.md", "two.md"}


def test_collection_sync_job_deletes_documents_gone_from_disk(tmp_path: Path) -> None:
    """A re-scan removes documents whose files vanished — the dir-delete self-heal.

    Directory-removal fires no per-file event, so the periodic reconcile relies
    on this: CollectionSyncJob's disk-vs-registry delta deletes documents no
    longer on disk. Here a file is indexed, then removed, then re-scanned.
    """
    db, settings, root = _fixture(tmp_path)
    (root / "keep.md").write_text("still here")
    (root / "gone.md").write_text("about to vanish")
    asyncio.run(
        CollectionSyncJob(db, settings, "col", root).run(
            _dummy_ctx(), TaskState(task_id="scan1", kind="sync")
        )
    )
    assert _docs(db) == {"keep.md", "gone.md"}

    (root / "gone.md").unlink()  # simulate the file/dir removal
    state = TaskState(task_id="scan2", kind="sync")
    rescan = CollectionSyncJob(db, settings, "col", root)
    asyncio.run(rescan.run(_dummy_ctx(), state))

    assert state.status == "completed"
    assert state.results["deleted"] == 1
    assert _docs(db) == {"keep.md"}  # the gone document was purged from the index


@pytest.mark.parametrize("kept_registry", [True, False])
def test_automatic_scan_preserves_disabled_child(
    tmp_path: Path, *, kept_registry: bool
) -> None:
    async def _run() -> None:
        db, settings, root = _fixture(tmp_path)
        child = root / "child"
        child.mkdir()
        gone = child / "gone.md"
        gone.write_text("indexed before disable")
        sibling = root / "sibling.md"
        sibling.write_text("indexed before removal")
        explicit = CollectionSyncJob(db, settings, "col", root)
        await explicit.run(_dummy_ctx(), TaskState(task_id="before", kind="sync"))
        assert _docs(db) == {"child/gone.md", "sibling.md"}
        if not kept_registry:
            with closing(SyncRegistry(settings.registry_path)) as conn:
                conn.files.delete_file(str(gone))
                conn.files.delete_file(str(sibling))

        marker = child / ".punt-labs/quarry/opt-out"
        marker.parent.mkdir(parents=True)
        marker.touch()
        gone.unlink()
        sibling.unlink()
        (child / "new.md").write_text("created while disabled")
        automatic = CollectionSyncJob(db, settings, "col", root, automatic=True)
        state = TaskState(task_id="automatic", kind="sync")
        await automatic.run(_dummy_ctx(), state)
        assert state.status == "completed"
        assert _docs(db) == {"child/gone.md"}
        with closing(SyncRegistry(settings.registry_path)) as conn:
            assert {r.document_name for r in conn.files.list_files("col")} == (
                {"child/gone.md"} if kept_registry else set()
            )

        await explicit.run(_dummy_ctx(), TaskState(task_id="explicit", kind="sync"))
        assert _docs(db) == {"child/new.md"}

    asyncio.run(_run())


def test_automatic_scan_preserves_disabled_child_symlink(tmp_path: Path) -> None:
    async def _run() -> None:
        db, settings, root = _fixture(tmp_path)
        child = root / "child"
        child.mkdir()
        target = root / "target.md"
        target.write_text("linked across a disabled boundary later")
        (child / "link.md").symlink_to(target)
        scan = CollectionSyncJob(db, settings, "col", root, automatic=True)
        await scan.run(_dummy_ctx(), TaskState(task_id="before", kind="sync"))
        assert _docs(db) == {"child/link.md", "target.md"}

        disabled = child / ".punt-labs/local/quarry/disabled"
        disabled.parent.mkdir(parents=True)
        disabled.touch()
        target.unlink()
        await scan.run(_dummy_ctx(), TaskState(task_id="disabled", kind="sync"))
        assert _docs(db) == {"child/link.md"}

        disabled.unlink()
        await scan.run(_dummy_ctx(), TaskState(task_id="reactivated", kind="sync"))
        assert _docs(db) == set()

    asyncio.run(_run())


def test_scan_indexes_only_enabled_child_under_disabled_parent(tmp_path: Path) -> None:
    async def _run() -> None:
        db, settings, root = _fixture(tmp_path)
        old = root / "old.md"
        old.write_text("indexed before the parent was disabled")
        scan = CollectionSyncJob(db, settings, "col", root, automatic=True)
        await scan.run(_dummy_ctx(), TaskState(task_id="before", kind="sync"))
        assert _docs(db) == {"old.md"}
        old.unlink()

        disabled = root / ".punt-labs/local/quarry/disabled"
        disabled.parent.mkdir(parents=True)
        disabled.touch()
        child = root / "child"
        enabled = child / ".punt-labs/quarry/enabled"
        enabled.parent.mkdir(parents=True)
        enabled.touch()
        (root / "outside.md").write_text("created under the disabled parent")
        (child / "inside.md").write_text("created under the enabled child")
        await scan.run(_dummy_ctx(), TaskState(task_id="after", kind="sync"))
        assert _docs(db) == {"old.md", "child/inside.md"}

    asyncio.run(_run())


def test_reactivated_child_reconciles_untracked_deleted_document(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        db, settings, root = _fixture(tmp_path)
        child = root / "child"
        child.mkdir()
        gone = child / "gone.md"
        gone.write_text("indexed before disable")
        (root / "sibling.md").write_text("still on disk")
        scan = CollectionSyncJob(db, settings, "col", root, automatic=True)
        await scan.run(_dummy_ctx(), TaskState(task_id="before", kind="sync"))
        assert _docs(db) == {"child/gone.md", "sibling.md"}
        with closing(SyncRegistry(settings.registry_path)) as conn:
            conn.deregister_directory("col", keep_data=True)

        marker = child / ".punt-labs/quarry/opt-out"
        marker.parent.mkdir(parents=True)
        marker.touch()
        gone.unlink()
        with closing(SyncRegistry(settings.registry_path)) as conn:
            conn.register_directory(root, "col")
        await scan.run(_dummy_ctx(), TaskState(task_id="disabled", kind="sync"))
        assert _docs(db) == {"child/gone.md", "sibling.md"}
        with closing(SyncRegistry(settings.registry_path)) as conn:
            assert {r.document_name for r in conn.files.list_files("col")} == {
                "sibling.md"
            }

        marker.unlink()
        await scan.run(_dummy_ctx(), TaskState(task_id="reactivated", kind="sync"))
        assert _docs(db) == {"sibling.md"}

    asyncio.run(_run())


def test_deregister_purge_after_queued_index_leaves_no_orphans(tmp_path: Path) -> None:
    """A deregister purge cleans up even a racing queued index job (DES-045 blocker).

    A FileIndexJob for the collection is admitted, then deregister removes the
    registry rows and routes a collection-wide purge onto the SAME FIFO worker.
    The insert runs first (and orphans its chunks — its registry upsert fails on
    the now-gone directory), then the purge deletes the whole collection, so no
    orphan chunk survives.  Routing the purge through the queue (not a direct
    out-of-queue delete) is what orders it after the insert.
    """
    base = tmp_path / "data" / "testdb"
    (base / "lancedb").mkdir(parents=True)
    root = tmp_path / "proj"
    root.mkdir()
    settings = Settings(
        lancedb_path=base / "lancedb", registry_path=base / "registry.db"
    )
    conn = SyncRegistry(settings.registry_path)
    try:
        conn.register_directory(root.resolve(), "col")
    finally:
        conn.close()
    (root / "x.md").write_text("indexable body text that will orphan then purge")

    async def _run() -> None:
        ctx = DaemonContext(settings, embedder=FakeEmbeddingBackend(_DIM))
        key = RouteKey(ctx.database_name, "col")
        # 1. an index job for the collection is admitted (in-flight).
        index_state = ctx.tasks.begin("index")
        job = FileIndexJob(
            ctx.database, ctx.settings, "col", root.resolve(), root.resolve() / "x.md"
        )
        assert ctx.ingest_queue.try_submit(key, job, index_state)
        # 2. deregister drops the registry rows, then purges THROUGH the queue —
        #    FIFO behind the index job, so it runs after the insert.
        dconn = SyncRegistry(settings.registry_path)
        try:
            dconn.deregister_directory("col")
        finally:
            dconn.close()
        purge_state = ctx.tasks.begin("deregister")
        purge_state.record({"deleted_chunks": 0})
        await RegistrationLifecycle(ctx).run_purge(purge_state, "col")
        await ctx.ingest_queue.aclose(drain_timeout=30.0)
        # 3. no orphan chunks survive for the deregistered collection.
        assert _docs(ctx.database) == set()

    asyncio.run(_run())


def test_registering_a_parent_purges_subsumed_child_chunks(tmp_path: Path) -> None:
    """Registering a parent over a child tears it down and purges its chunks.

    A child collection has an in-flight FileIndexJob whose chunks orphan once the
    parent registration deletes the child's directories row.  _run_register must
    route a collection-wide purge onto the child's FIFO — behind the insert — so
    no orphan chunk survives in the subsumed collection.
    """
    base = tmp_path / "data" / "testdb"
    (base / "lancedb").mkdir(parents=True)
    parent = tmp_path / "proj"
    child = parent / "sub"
    child.mkdir(parents=True)
    settings = Settings(
        lancedb_path=base / "lancedb", registry_path=base / "registry.db"
    )
    conn = SyncRegistry(settings.registry_path)
    try:
        conn.register_directory(child.resolve(), "child-col")
    finally:
        conn.close()
    (child / "x.md").write_text("indexable body text that will orphan then purge")

    async def _run() -> None:
        ctx = DaemonContext(settings, embedder=FakeEmbeddingBackend(_DIM))
        key = RouteKey(ctx.database_name, "child-col")
        # 1. an index job for the child collection is admitted (in-flight).
        index_state = ctx.tasks.begin("index")
        job = FileIndexJob(
            ctx.database,
            ctx.settings,
            "child-col",
            child.resolve(),
            child.resolve() / "x.md",
        )
        assert ctx.ingest_queue.try_submit(key, job, index_state)
        # 2. registering the parent subsumes child-col and purges it THROUGH the
        #    queue — FIFO behind the index job, so the purge runs after the insert.
        reg_state = ctx.tasks.begin("register")
        await RegistrationLifecycle(ctx).run_register(
            reg_state, parent.resolve(), "parent-col"
        )
        assert reg_state.status == "completed"
        assert reg_state.results["subsumed"] == ["child-col"]
        await ctx.ingest_queue.aclose(drain_timeout=30.0)
        # 3. no orphan chunks survive in the subsumed child collection.
        assert _docs(ctx.database) == set()

    asyncio.run(_run())


def _lifecycle_fixture(tmp_path: Path) -> tuple[Settings, Path]:
    base = tmp_path / "data" / "testdb"
    (base / "lancedb").mkdir(parents=True)
    settings = Settings(
        lancedb_path=base / "lancedb", registry_path=base / "registry.db"
    )
    parent = tmp_path / "proj"
    (parent / "sub").mkdir(parents=True)
    conn = SyncRegistry(settings.registry_path)
    try:
        conn.register_directory(parent.resolve(), "parent-col")
    finally:
        conn.close()
    return settings, parent


def test_registration_waits_for_activation_before_starting_watch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, parent = _lifecycle_fixture(tmp_path)
    project = parent.with_name("fresh")
    (project / ".git").mkdir(parents=True)
    (project / ".git/HEAD").touch()
    marker = project / ".punt-labs/quarry/enabled"
    marker.parent.mkdir(parents=True)

    async def _run() -> None:
        ctx = DaemonContext(settings, embedder=FakeEmbeddingBackend(_DIM))
        lifecycle = RegistrationLifecycle(ctx)
        state = lifecycle.begin({"confirm_registry_only": True})
        seen: list[bool] = []

        async def start_watch(_loop: object, _collection: str, _root: Path) -> None:
            seen.append(marker.exists())

        monkeypatch.setattr(type(ctx.watch_loop), "start_watching", start_watch)
        task = asyncio.create_task(lifecycle.run_register(state, project, "fresh"))
        async with asyncio.timeout(3):
            while state.status not in ("completed", "failed"):
                await asyncio.sleep(0.01)
            assert state.status == "completed"
            marker.touch()
            await task
        assert seen == [True]

    asyncio.run(_run())


def test_a_registration_refusal_is_returned_to_the_client_and_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings, parent = _lifecycle_fixture(tmp_path)

    async def _run() -> TaskState:
        ctx = DaemonContext(settings, embedder=FakeEmbeddingBackend(_DIM))
        state = ctx.tasks.begin("register")
        with caplog.at_level(logging.WARNING):
            await RegistrationLifecycle(ctx).run_register(
                state, (parent / "sub").resolve(), "child-col"
            )
        return state

    state = asyncio.run(_run())
    assert state.status == "failed"
    assert state.error is not None
    assert state.error.startswith("directory covered by a parent registration; ")
    assert state.error.endswith("named in the quarry logs)")
    assert state.error in caplog.text
    assert "parent-col" in caplog.text
    assert not [r for r in caplog.records if r.exc_info]


def test_a_stray_value_error_in_registration_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings, parent = _lifecycle_fixture(tmp_path)

    def _boom(*_a: object, **_k: object) -> None:
        detail = "unexpected /home/me/secret/path"
        raise ValueError(detail)

    monkeypatch.setattr(RegistrationDecision, "commit", _boom)

    async def _run() -> TaskState:
        ctx = DaemonContext(settings, embedder=FakeEmbeddingBackend(_DIM))
        state = ctx.tasks.begin("register")
        with caplog.at_level(logging.WARNING):
            await RegistrationLifecycle(ctx).run_register(
                state, (parent / "sub").resolve(), "child-col"
            )
        return state

    state = asyncio.run(_run())
    assert state.error == "internal error: ValueError"
    assert "ValueError" in caplog.text  # the log names the class and the frames ...
    assert "_boom" in caplog.text
    assert "/home/me/secret/path" not in caplog.text  # ... and never the message


def test_subsume_purge_failure_is_logged_and_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A subsumed child whose purge cannot be admitted is surfaced, never swallowed.

    With the queue permanently full and a zero admission deadline, the subsume
    purge fails.  Register itself still completes, but the failed child must be
    logged and recorded in the task result — an unpurged child leaves orphan
    chunks with no reconcile backstop, so silence would hide unrecoverable data.
    """
    base = tmp_path / "data" / "testdb"
    (base / "lancedb").mkdir(parents=True)
    parent = tmp_path / "proj"
    child = parent / "sub"
    child.mkdir(parents=True)
    settings = Settings(
        lancedb_path=base / "lancedb", registry_path=base / "registry.db"
    )
    conn = SyncRegistry(settings.registry_path)
    try:
        conn.register_directory(child.resolve(), "child-col")
    finally:
        conn.close()

    monkeypatch.setattr("quarry.daemon.purge_service._PURGE_SUBMIT_DEADLINE_S", 0.0)

    async def _run() -> None:
        ctx = DaemonContext(settings, embedder=FakeEmbeddingBackend(_DIM))
        # A permanently-full queue: the purge can never be admitted.  Patch the
        # class (IngestQueue is __slots__ed, so the instance attr is read-only).
        monkeypatch.setattr(IngestQueue, "try_submit", lambda *_a, **_k: False)
        reg_state = ctx.tasks.begin("register")
        with caplog.at_level(logging.WARNING):
            await RegistrationLifecycle(ctx).run_register(
                reg_state, parent.resolve(), "parent-col"
            )
        # Register succeeds; the failed child is both logged and reported.
        assert reg_state.status == "completed"
        assert reg_state.results["subsume_purge_failed"] == ["child-col"]
        assert "subsume purge failed for collection child-col" in caplog.text

    asyncio.run(_run())


def test_index_one_does_not_reembed_unchanged_content(tmp_path: Path) -> None:
    """A second index of byte-identical content must not embed anything again.

    A watch event fires on any write, including the many that leave content
    identical (an editor's save-in-place, a `git checkout` restoring the same
    bytes, a `touch`).  Re-embedding on those is pure waste: the same vectors
    are recomputed and the same rows deleted and rewritten.
    """
    db, settings, root = _fixture(tmp_path)
    (root / "a.md").write_text("# Title\n\nsome indexable body text here")
    conn = SyncRegistry(settings.registry_path)
    try:
        indexer = SingleFileIndexer(
            db.store, conn, settings, collection="col", resolved=root
        )
        first = FakeEmbeddingBackend(_DIM)
        with patched_embedder(first):
            indexer.index_one(root / "a.md")
        assert first.embedded  # the first pass really did embed

        second = FakeEmbeddingBackend(_DIM)
        with patched_embedder(second):
            outcome = indexer.index_one(root / "a.md")
    finally:
        conn.close()
    assert outcome.error is None
    assert not second.embedded
    assert "a.md" in _docs(db)  # the chunks are still there, not deleted


def test_index_one_planning_refusal_keeps_its_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refusal is URL-free by construction, so the file's error keeps it."""
    from quarry.content_guard import UnindexableContentError

    db, settings, root = _fixture(tmp_path)
    (root / "d.md").write_text("body")

    def _refuse(*_args: object, **_kwargs: object) -> object:
        msg = "binary content rejected: pdf header"
        raise UnindexableContentError(msg)

    monkeypatch.setattr("quarry.ingestion.file_indexer.plan_file_chunks", _refuse)
    conn = SyncRegistry(settings.registry_path)
    try:
        outcome = SingleFileIndexer(
            db.store, conn, settings, collection="col", resolved=root
        ).index_one(root / "d.md")
    finally:
        conn.close()
    assert outcome.error == "d.md: binary content rejected: pdf header"
