"""Hermetic tests for the WatchLoop producer.

The loop is driven by a synthetic :class:`FsEventSource` and a recording queue —
no watchdog, no real ONNX, no LanceDB writes — so debounce coalescing, the bulk
threshold, delete routing, register/deregister ordering, the single-writer
route key, and the never-crash-the-loop contract are asserted deterministically.
The recording queue captures the ``(RouteKey, IngestUnit)`` submissions the loop
would hand to the real queue.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Self, cast, final
from unittest.mock import patch

import pytest

from quarry.config import Settings
from quarry.daemon.collection_finalize_job import CollectionFinalizeJob
from quarry.daemon.finalize_job import CollectionPurgeJob
from quarry.daemon.fs_events import FsEvent
from quarry.daemon.index_jobs import CollectionSyncJob, DocumentDeleteJob, FileIndexJob
from quarry.daemon.registration_lifecycle import RegistrationLifecycle
from quarry.daemon.route_key import RouteKey
from quarry.daemon.tasks import TaskRegistry
from quarry.daemon.watch_loop import WatchLoop
from quarry.daemon.watch_paths import WatchPaths
from quarry.daemon.watch_reconcile import WatchReconciler
from quarry.daemon.watch_recovery import RetryDelay, WatchRecovery
from quarry.daemon.watch_roots import WatchRoots
from quarry.daemon.watch_roster import WatchRoster
from quarry.home_paths import HomeUnresolvedError, QuarryHome
from quarry.sync_registry import SyncRegistry
from tests.inert_git import plant_repository


def _reconciler(loop: WatchLoop) -> WatchReconciler:
    """Return the started loop's reconciler (present once ``start`` ran)."""
    assert loop._reconciler is not None
    return loop._reconciler


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from quarry.daemon.context import DaemonContext
    from quarry.daemon.ingest_unit import IngestUnit
    from quarry.daemon.task_state import TaskState


@final
class _RecordingQueue:
    """Capture every submission; admit or shed per configuration."""

    __slots__ = (
        "admit",
        "admitted_index",
        "boom",
        "fail_index",
        "index_limit",
        "scan_result",
        "submitted",
    )

    submitted: list[tuple[RouteKey, IngestUnit]]
    boom: bool
    admit: bool
    fail_index: bool
    scan_result: dict[str, object]
    index_limit: int | None
    admitted_index: int

    def __new__(
        cls,
        *,
        admit: bool = True,
        boom: bool = False,
        fail_index: bool = False,
        index_limit: int | None = None,
        scan_result: dict[str, object] | None = None,
    ) -> Self:
        self = super().__new__(cls)
        self.submitted = []
        self.admit = admit
        self.boom = boom
        self.fail_index = fail_index
        self.scan_result = scan_result or {}
        self.index_limit = index_limit
        self.admitted_index = 0
        return self

    def try_submit(self, key: RouteKey, job: IngestUnit, state: TaskState) -> bool:
        if self.boom:
            msg = "queue boom"
            raise RuntimeError(msg)
        self.submitted.append((key, job))
        capped = (
            isinstance(job, FileIndexJob)
            and self.index_limit is not None
            and self.admitted_index >= self.index_limit
        )
        if not self.admit or capped:
            state.fail("queue refused")
            return False
        if isinstance(job, FileIndexJob):
            self.admitted_index += 1
        # Simulate the worker running the admitted job: a CollectionSyncJob
        # reports its injected per-file result; a FileIndexJob fails at run time
        # when fail_index is set (the admitted-then-failed case).
        if isinstance(job, FileIndexJob) and self.fail_index:
            state.fail("index boom")
        elif isinstance(job, CollectionSyncJob):
            state.complete(self.scan_result)
        else:
            state.complete({})
        return True

    def jobs(self, kind: type) -> list[IngestUnit]:
        """Return every submitted job that is an instance of *kind*."""
        return [job for _key, job in self.submitted if isinstance(job, kind)]


@final
class _FakeDatabase:
    """Stand-in DB whose catalog reports no chunks, so the orphan sweep is a no-op."""

    __slots__ = ("_cols",)

    _cols: list[dict[str, object]]

    def __new__(cls) -> Self:
        self = super().__new__(cls)
        self._cols = []
        return self

    @property
    def catalog(self) -> Self:
        return self

    def list_collections(self) -> list[dict[str, object]]:
        return self._cols


@final
class _FakeSource:
    """A synthetic FsEventSource: record scheduled trees, emit events on demand."""

    __slots__ = ("_dead_handles", "_watches", "null_handle", "stopped")

    _watches: dict[object, tuple[Path, Callable[[FsEvent], None]]]
    _dead_handles: set[object]
    null_handle: bool
    stopped: bool

    def __new__(cls, *, null_handle: bool = False) -> Self:
        self = super().__new__(cls)
        self._watches = {}
        self._dead_handles = set()
        self.null_handle = null_handle
        self.stopped = False
        return self

    def schedule(
        self, root: Path, on_event: Callable[[FsEvent], None]
    ) -> object | None:
        # null_handle mimics inotify ENOSPC: the tree is scheduled but no handle
        # is returned, so the roster records it as watched-but-unobserved.
        handle = None if self.null_handle else object()
        self._watches[handle] = (Path(root), on_event)
        return handle

    def unschedule(self, handle: object | None) -> None:
        self._watches.pop(handle, None)
        self._dead_handles.discard(handle)

    def is_alive(self, handle: object | None) -> bool:
        return (
            handle is not None
            and handle in self._watches
            and (handle not in self._dead_handles)
        )

    def kill(self, handle: object | None) -> None:
        """Simulate the background thread behind *handle* dying (test-only)."""
        if handle is not None:
            self._dead_handles.add(handle)

    def stop(self) -> None:
        self.stopped = True

    def emit(self, root: Path, event: FsEvent) -> None:
        """Fire *event* to every handler watching *root*."""
        for watched_root, on_event in list(self._watches.values()):
            if watched_root == Path(root):
                on_event(event)

    @property
    def watch_count(self) -> int:
        return len(self._watches)


def _register(settings: Settings, directory: Path, collection: str) -> None:
    conn = SyncRegistry(settings.registry_path)
    try:
        conn.register_directory(directory, collection)
    finally:
        conn.close()


def _build(
    tmp_path: Path,
    *,
    queue: _RecordingQueue,
    bulk: int = 5,
    enabled: bool = True,
    optimize_interval: float = 30.0,
    safety_scan_s: float = 0.0,  # drive _reconcile directly; no background timer
) -> tuple[DaemonContext, Path]:
    """Return a fake daemon context and the resolved watched root for 'col'."""
    data = tmp_path / "data"
    (data / "testdb").mkdir(parents=True)
    watched = tmp_path / "proj"
    watched.mkdir()
    settings = Settings(
        quarry_root=data,
        lancedb_path=data / "testdb" / "lancedb",
        registry_path=data / "testdb" / "registry.db",
        watch_enabled=enabled,
        watch_debounce_s=0.03,
        watch_max_delay_s=0.3,
        watch_bulk_threshold=bulk,
        watch_safety_scan_s=safety_scan_s,
        watch_optimize_min_interval_s=optimize_interval,
    )
    _register(settings, watched.resolve(), "col")
    ctx = SimpleNamespace(
        settings=settings,
        ingest_queue=queue,
        tasks=TaskRegistry(),
        database=_FakeDatabase(),
        database_name="testdb",
    )
    return cast("DaemonContext", ctx), watched.resolve()


def _fs(path: Path, *, deleted: bool = False) -> FsEvent:
    return FsEvent(path, deleted=deleted)


def _write(root: Path, name: str) -> Path:
    """Create an indexable file under *root* (a real modify event implies it exists)."""
    path = root / name
    path.write_text("indexable body text")
    return path


def test_start_submits_initial_scan_and_finalize_per_collection(tmp_path: Path) -> None:
    """On start, each registered collection gets a bulk scan + a finalize."""

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, _root = _build(tmp_path, queue=queue)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        assert len(queue.jobs(CollectionSyncJob)) == 1
        assert len(queue.jobs(CollectionFinalizeJob)) == 1
        assert source.watch_count == 1
        await loop.stop()

    asyncio.run(_run())


def test_checkout_watch_follows_effective_markers(tmp_path: Path) -> None:
    """Keep the registration, but stop observing and scanning when opted out."""

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, root = _build(tmp_path, queue=queue)
        plant_repository(root)
        (root / ".git/HEAD").write_text("ref: refs/heads/main\n")
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        try:
            assert source.watch_count == 0
            assert not queue.jobs(CollectionSyncJob)
            marker = root / ".punt-labs/quarry/enabled"
            marker.parent.mkdir(parents=True)
            marker.touch()
            await _reconciler(loop).run_once()
            assert source.watch_count == 1
            scans = len(queue.jobs(CollectionSyncJob))
            assert scans > 0
            override = root / ".punt-labs/local/quarry/disabled"
            override.parent.mkdir(parents=True)
            override.touch()
            await _reconciler(loop).run_once()
            assert source.watch_count == 0
            assert len(queue.jobs(CollectionSyncJob)) == scans
        finally:
            await loop.stop()

    asyncio.run(_run())


def test_enabled_children_are_watched_under_disabled_registration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_thread = threading.get_ident()
    discovery_threads: list[int] = []
    discover = WatchRoots._enabled_descendants

    def record_discovery(root: Path) -> tuple[Path, ...]:
        discovery_threads.append(threading.get_ident())
        return discover(root)

    monkeypatch.setattr(
        WatchRoots, "_enabled_descendants", staticmethod(record_discovery)
    )

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, root = _build(tmp_path, queue=queue)
        disabled = root / ".punt-labs/local/quarry/disabled"
        disabled.parent.mkdir(parents=True)
        disabled.touch()
        children = [root / "first", root / "second"]
        for child in children:
            enabled = child / ".punt-labs/quarry/enabled"
            enabled.parent.mkdir(parents=True)
            enabled.touch()
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        try:
            assert source.watch_count == 2
            queue.submitted.clear()
            source.emit(root, _fs(_write(root, "outside.md")))
            for child in children:
                source.emit(child, _fs(_write(child, "inside.md")))
            await asyncio.sleep(0.15)
            assert {
                (job.resolved_root, job.path)
                for _, job in queue.submitted
                if isinstance(job, FileIndexJob)
            } == {(root, child / "inside.md") for child in children}

            for kind in ("automatic-sync", "sync"):
                queue.submitted.clear()
                await loop.request_scan(ctx.tasks.begin(kind))
                scans = queue.jobs(CollectionSyncJob)
                assert len(scans) == 1
                scan = scans[0]
                assert isinstance(scan, CollectionSyncJob)
                assert scan.resolved_root == root
                assert scan.automatic == (kind == "automatic-sync")

            (children[0] / ".punt-labs/quarry/enabled").unlink()
            await _reconciler(loop).run_once()
            assert source.watch_count == 1
        finally:
            await loop.stop()

    asyncio.run(_run())
    assert discovery_threads and loop_thread not in discovery_threads


def test_start_warns_when_the_safety_scan_backstop_is_disabled(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """``watch_safety_scan_s=0`` removes the only backstop for a missed
    live-watch event -- start() must log that loudly, not just document it
    in a comment on the settings field.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, _root = _build(tmp_path, queue=queue, safety_scan_s=0.0)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        with caplog.at_level(logging.WARNING):
            await loop.start()
        await loop.stop()

    asyncio.run(_run())
    assert any("watch_safety_scan_s=0" in record.message for record in caplog.records)


def test_start_does_not_warn_when_the_safety_scan_backstop_is_enabled(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A positive ``watch_safety_scan_s`` runs the backstop silently."""

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, _root = _build(tmp_path, queue=queue, safety_scan_s=300.0)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        with caplog.at_level(logging.WARNING):
            await loop.start()
        await loop.stop()

    asyncio.run(_run())
    assert not any(
        "watch_safety_scan_s=0" in record.message for record in caplog.records
    )


def test_watch_state_watched_for_a_live_handle(tmp_path: Path) -> None:
    """A collection with a live observer handle reports "watched"."""

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, _root = _build(tmp_path, queue=queue)  # registers "col"
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        assert loop.watch_state("col") == "watched"
        await loop.stop()

    asyncio.run(_run())


def test_watch_state_degraded_for_a_dead_emitter_thread(tmp_path: Path) -> None:
    """A live handle whose background thread has died flips to "degraded",
    not "watched" (djb minor) -- watch_handle_present alone cannot see
    this; the emitter's own liveness must be checked too.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, _root = _build(tmp_path, queue=queue)  # registers "col"
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        assert loop.watch_state("col") == "watched"
        (handle,) = source._watches
        source.kill(handle)
        assert loop.watch_state("col") == "degraded"
        await loop.stop()

    asyncio.run(_run())


def test_watch_state_degraded_for_a_none_handle(tmp_path: Path) -> None:
    """A schedule() failure (None handle) reports "degraded", not "watched"."""

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, _root = _build(tmp_path, queue=queue)  # registers "col"
        source = _FakeSource(null_handle=True)
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        assert loop.watch_state("col") == "degraded"
        await loop.stop()

    asyncio.run(_run())


@pytest.mark.asyncio
async def test_recovery_continues_during_stalled_safety_scan(tmp_path: Path) -> None:
    ctx, _ = _build(tmp_path, queue=_RecordingQueue(), safety_scan_s=0.05)
    source = _FakeSource()
    loop = WatchLoop(ctx, source=source)
    started = asyncio.Event()
    retired = asyncio.Event()

    async def stalled(_self: WatchReconciler) -> bool:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            retired.set()
        return True

    with patch.object(WatchReconciler, "run_once", stalled):
        await loop.start()
        try:
            async with asyncio.timeout(3):
                await started.wait()
                (handle,) = source._watches
                source.kill(handle)
                while loop.watch_state("col") != "watched":
                    await asyncio.sleep(0.02)
        finally:
            await loop.stop()
        assert retired.is_set()


@pytest.mark.asyncio
async def test_partial_watch_repair_scans_only_on_new_recovery(tmp_path: Path) -> None:
    queue = _RecordingQueue()
    ctx, root = _build(tmp_path, queue=queue)
    disabled = root / ".punt-labs/local/quarry/disabled"
    disabled.parent.mkdir(parents=True)
    disabled.touch()
    first, second = root / "first", root / "second"
    for tree in (first, second):
        enabled = tree / ".punt-labs/quarry/enabled"
        enabled.parent.mkdir(parents=True)
        enabled.touch()
    source = _FakeSource()
    loop = WatchLoop(ctx, source=source)
    await loop.start()
    try:
        queue.submitted.clear()
        for handle in source._watches:
            source.kill(handle)
        _write(first, "missed.md")
        schedule = source.schedule

        def partial_outage(
            _source: _FakeSource, tree: Path, on_event: Callable[[FsEvent], None]
        ) -> object | None:
            return None if tree == second else schedule(tree, on_event)

        key = RouteKey("testdb", "col")
        recovery = WatchRecovery(_reconciler(loop)._deps)
        with patch.object(_FakeSource, "schedule", partial_outage):
            await recovery.check()
            assert loop.watch_state("col") == "degraded"
            assert key in recovery._retries
            scans = queue.jobs(CollectionSyncJob)
            assert len(scans) == 1
            assert isinstance(scans[0], CollectionSyncJob)
            assert scans[0].automatic and scans[0].resolved_root == root
            recovery._retries[key] = RetryDelay()
            await recovery.check()
            assert len(queue.jobs(CollectionSyncJob)) == 1
        recovery._retries[key] = RetryDelay()
        await recovery.check()
        assert loop.watch_state("col") == "watched"
        assert key not in recovery._retries
        assert len(queue.jobs(CollectionSyncJob)) == 2
        (second / ".punt-labs/quarry/enabled").unlink()
        await recovery.check()
        assert loop.watch_state("col") == "watched"
        assert [path for path, _ in source._watches.values()] == [first]
    finally:
        await loop.stop()


@pytest.mark.asyncio
async def test_recovery_backoff_caps_delay_and_resets(tmp_path: Path) -> None:
    queue = _RecordingQueue()
    ctx, _ = _build(tmp_path, queue=queue)
    source = _FakeSource(null_handle=True)
    loop = WatchLoop(ctx, source=source)
    await loop.start()
    try:
        recovery = WatchRecovery(_reconciler(loop)._deps)
        key = RouteKey("testdb", "col")
        for delay in [2, 4, 8, 16, 32, *([60] * 12)]:
            await recovery.check()
            retry = recovery._retries[key]
            assert retry.delay == delay
            source.null_handle = False
            await recovery.check()
            assert loop.watch_state("col") == "degraded"
            source.null_handle = True
            recovery._retries[key] = RetryDelay(delay=retry.delay)
        source.null_handle = False
        await recovery.check()
        assert loop.watch_state("col") == "watched"
        assert key not in recovery._retries
        assert len(queue.jobs(CollectionSyncJob)) == 2
    finally:
        await loop.stop()


@pytest.mark.asyncio
async def test_partial_roster_never_tears_down_other_databases(tmp_path: Path) -> None:
    ctx, root = _build(tmp_path, queue=_RecordingQueue())
    source = _FakeSource()
    loop = WatchLoop(ctx, source=source)
    await loop.start()
    try:
        key = RouteKey("sibling", "col")
        assert loop._roster is not None
        roots = WatchRoots(root, (root,), automatic=True)
        loop._roster.watch(key, roots, lambda _: None)
        with patch(
            "quarry.database_roster.DatabaseRoster.members", side_effect=OSError
        ):
            await _reconciler(loop).run_once()
        assert loop._roster.watch_handle_alive(key)
    finally:
        await loop.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("at_boot", [False, True])
async def test_home_recovery_rechecks_checkout_without_safety_scan(
    tmp_path: Path, *, at_boot: bool
) -> None:
    queue = _RecordingQueue()
    ctx, root = _build(tmp_path, queue=queue)
    marker = root / ".punt-labs/quarry/enabled"
    marker.parent.mkdir(parents=True)
    marker.touch()
    source = _FakeSource()
    loop = WatchLoop(ctx, source=source)
    try:
        if not at_boot:
            await loop.start()
            assert loop.watch_state("col") == "watched"
            queue.submitted.clear()
        with patch.object(
            QuarryHome, "home", side_effect=HomeUnresolvedError("no home")
        ):
            if at_boot:
                await loop.start()
            async with asyncio.timeout(3):
                while loop.watch_state("col") != "scan-only":
                    await asyncio.sleep(0.02)
            assert source.watch_count == 0
            assert not queue.jobs(CollectionSyncJob)
            await loop.request_scan(ctx.tasks.begin("sync"))
            assert len(queue.jobs(CollectionSyncJob)) == 1
        async with asyncio.timeout(6):
            while loop.watch_state("col") != "watched":
                await asyncio.sleep(0.02)
        assert source.watch_count == 1
        assert len(queue.jobs(CollectionSyncJob)) == 2
    finally:
        await loop.stop()


@pytest.mark.asyncio
async def test_retry_start_after_registry_outage(tmp_path: Path) -> None:
    queue = _RecordingQueue()
    ctx, _ = _build(tmp_path, queue=queue)
    loop = WatchLoop(ctx, source=_FakeSource())
    try:
        with patch.object(
            WatchRoster, "registrations", side_effect=sqlite3.OperationalError
        ):
            await loop.start()
        async with asyncio.timeout(4):
            while loop.watch_state("col") != "watched":
                await asyncio.sleep(0.02)
        assert len(queue.jobs(CollectionSyncJob)) == 1
    finally:
        await loop.stop()


@pytest.mark.asyncio
async def test_recovery_refuses_redirected_registration(tmp_path: Path) -> None:
    queue = _RecordingQueue()
    ctx, root = _build(tmp_path, queue=queue)
    source = _FakeSource(null_handle=True)
    loop = WatchLoop(ctx, source=source)
    await loop.start()
    try:
        outside = tmp_path / "other"
        outside.mkdir()
        root.rename(tmp_path / "original")
        root.symlink_to(outside, target_is_directory=True)
        source.null_handle = False
        await WatchRecovery(_reconciler(loop)._deps).check()
        await _reconciler(loop).run_once()
        assert source.watch_count == 0
        assert len(queue.jobs(CollectionSyncJob)) == 1
    finally:
        await loop.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("backing_off", [False, True])
async def test_local_disable_retires_live_and_pending_watches(
    tmp_path: Path, *, backing_off: bool
) -> None:
    queue = _RecordingQueue()
    ctx, root = _build(tmp_path, queue=queue)
    source = _FakeSource(null_handle=backing_off)
    loop = WatchLoop(ctx, source=source)
    await loop.start()
    try:
        recovery = WatchRecovery(_reconciler(loop)._deps)
        await recovery.check()
        assert bool(recovery._retries) == backing_off
        disabled = root / ".punt-labs/local/quarry/disabled"
        disabled.parent.mkdir(parents=True)
        disabled.touch()
        with patch.object(WatchRoster, "registrations", side_effect=OSError):
            await recovery.check()
        assert not recovery._retries
        assert source.watch_count == 0
        assert loop.watch_state("col") == "scan-only"
        assert len(queue.jobs(CollectionSyncJob)) == 1
    finally:
        await loop.stop()


@pytest.mark.asyncio
async def test_disable_during_discovery_vetoes_late_repair(tmp_path: Path) -> None:
    queue = _RecordingQueue()
    ctx, root = _build(tmp_path, queue=queue)
    source = _FakeSource(null_handle=True)
    loop = WatchLoop(ctx, source=source)
    await loop.start()
    try:
        disabled = root / ".punt-labs/local/quarry/disabled"
        disabled.parent.mkdir(parents=True)
        source.null_handle = False
        stale = WatchRoots(root, (root,), automatic=True)

        async def late_plan(*_args: object) -> WatchRoots:
            disabled.touch()
            return stale

        with patch.object(WatchPaths, "plan_current", side_effect=late_plan):
            await WatchRecovery(_reconciler(loop)._deps).check()
        assert source.watch_count == 0
        assert loop.watch_state("col") == "scan-only"
        assert len(queue.jobs(CollectionSyncJob)) == 1
    finally:
        await loop.stop()


@pytest.mark.asyncio
async def test_recovery_honors_opt_out_and_restart(tmp_path: Path) -> None:
    queue = _RecordingQueue()
    ctx, root = _build(tmp_path, queue=queue)
    source = _FakeSource(null_handle=True)
    loop = WatchLoop(ctx, source=source)
    await loop.start()
    try:
        disabled = root / ".punt-labs/local/quarry/disabled"
        disabled.parent.mkdir(parents=True)
        disabled.touch()
        source.null_handle = False
        async with asyncio.timeout(3):
            while loop.watch_state("col") != "scan-only":
                await asyncio.sleep(0.02)
        assert source.watch_count == 0
        assert len(queue.jobs(CollectionSyncJob)) == 1
    finally:
        await loop.stop()
    restarted = WatchLoop(ctx, source=_FakeSource())
    await restarted.start()
    try:
        assert restarted.watch_state("col") == "scan-only"
        disabled.unlink()
        await _reconciler(restarted).run_once()
        assert restarted.watch_state("col") == "watched"
    finally:
        await restarted.stop()


@pytest.mark.asyncio
async def test_watch_recovers_without_safety_scans(tmp_path: Path) -> None:
    queue = _RecordingQueue()
    ctx, root = _build(tmp_path, queue=queue)
    source = _FakeSource(null_handle=True)
    loop = WatchLoop(ctx, source=source)
    await loop.start()
    try:
        assert loop.watch_state("col") == "degraded"
        source.null_handle = False
        async with asyncio.timeout(4):
            while loop.watch_state("col") != "watched":
                await asyncio.sleep(0.02)
            (handle,) = source._watches
            source.kill(handle)
            while loop.watch_state("col") != "watched":
                await asyncio.sleep(0.02)
        assert source.watch_count == 1
        assert len(queue.jobs(CollectionSyncJob)) == 3
        source.emit(root, _fs(_write(root, "recovered.md")))
        await asyncio.sleep(0.15)
        assert len(queue.jobs(FileIndexJob)) == 1
    finally:
        await loop.stop()


def test_watch_state_scan_only_for_an_unregistered_collection(tmp_path: Path) -> None:
    """A collection the roster has never tracked reports "scan-only"."""

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, _root = _build(tmp_path, queue=queue)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        assert loop.watch_state("never-registered") == "scan-only"
        await loop.stop()

    asyncio.run(_run())


def test_watch_state_scan_only_when_the_observer_is_disabled(tmp_path: Path) -> None:
    """watch_enabled=false means every collection reads "scan-only"."""

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, _root = _build(tmp_path, queue=queue, enabled=False)  # registers "col"
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        assert loop.watch_state("col") == "scan-only"
        await loop.stop()

    asyncio.run(_run())


def test_watch_state_scan_only_before_start(tmp_path: Path) -> None:
    """Before start() ever runs, watch_state is the safe scan-only default."""

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, _root = _build(tmp_path, queue=queue)
        loop = WatchLoop(ctx, source=_FakeSource())
        assert loop.watch_state("col") == "scan-only"

    asyncio.run(_run())


def test_ten_edits_coalesce_to_one_file_index_job(tmp_path: Path) -> None:
    """Ten modify events for one file submit exactly one FileIndexJob."""

    async def _run() -> None:
        queue = _RecordingQueue()
        # optimize_interval=0 disables the finalize throttle: this test is about
        # debounce coalescing (ten events -> one index job), so the finalize
        # should fire per batch, not be deferred by the rate-limiter.
        ctx, root = _build(tmp_path, queue=queue, optimize_interval=0.0)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        queue.submitted.clear()
        target = _write(root, "a.md")
        for _ in range(10):
            source.emit(root, _fs(target))
        await asyncio.sleep(0.15)
        index_jobs = queue.jobs(FileIndexJob)
        assert len(index_jobs) == 1
        assert cast("FileIndexJob", index_jobs[0]).path == target
        # Quiescence submits exactly one coalesced finalize behind the file job.
        assert len(queue.jobs(CollectionFinalizeJob)) == 1
        await loop.stop()

    asyncio.run(_run())


def test_burst_above_threshold_collapses_to_one_scan(tmp_path: Path) -> None:
    """More than watch_bulk_threshold changed files submit one CollectionSyncJob."""

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, root = _build(tmp_path, queue=queue, bulk=5)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        queue.submitted.clear()
        for i in range(6):
            source.emit(root, _fs(_write(root, f"f{i}.md")))
        await asyncio.sleep(0.15)
        assert len(queue.jobs(CollectionSyncJob)) == 1
        assert queue.jobs(FileIndexJob) == []

    asyncio.run(_run())


def test_sustained_bulk_churn_coalesces_finalize(tmp_path: Path) -> None:
    """Bulk churn (branch switch/rebase) must not finalize every window.

    The bulk path indexes each burst but throttles the heavy finalize just like
    the per-file delta path — otherwise sustained bulk batches storm optimize+FTS
    and defeat the CPU envelope this change enforces.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, root = _build(tmp_path, queue=queue, bulk=5, optimize_interval=0.5)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        # The initial scan finalized and stamped the throttle clock; let it expire
        # so the first burst below fires immediately (not coalesced behind start).
        await asyncio.sleep(0.55)
        queue.submitted.clear()
        # Burst 1: > threshold distinct files → one bulk scan + the first finalize.
        for i in range(6):
            source.emit(root, _fs(_write(root, f"a{i}.md")))
        await asyncio.sleep(0.15)
        assert len(queue.jobs(CollectionSyncJob)) == 1
        assert len(queue.jobs(CollectionFinalizeJob)) == 1  # first fires immediately
        # Burst 2 within the throttle interval → indexed, finalize COALESCED.
        for i in range(6):
            source.emit(root, _fs(_write(root, f"b{i}.md")))
        await asyncio.sleep(0.15)
        assert len(queue.jobs(CollectionSyncJob)) == 2  # both bursts re-scanned
        assert len(queue.jobs(CollectionFinalizeJob)) == 1  # not 2 — coalesced
        # After the interval, the single coalesced trailing finalize lands.
        await asyncio.sleep(0.6)
        assert len(queue.jobs(CollectionFinalizeJob)) == 2
        await loop.stop()

    asyncio.run(_run())


def test_delete_event_submits_document_delete_job(tmp_path: Path) -> None:
    """A removed file submits a DocumentDeleteJob for its registry document name."""

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, root = _build(tmp_path, queue=queue)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        queue.submitted.clear()
        source.emit(root, _fs(root / "gone.md", deleted=True))
        await asyncio.sleep(0.15)
        deletes = queue.jobs(DocumentDeleteJob)
        assert len(deletes) == 1
        assert cast("DocumentDeleteJob", deletes[0]).documents == ("gone.md",)

    asyncio.run(_run())


def test_all_submissions_route_to_one_key_per_collection(tmp_path: Path) -> None:
    """Every submission for a collection shares one (database, collection) key.

    The single-writer-per-table invariant is the queue's, but it holds only if
    the producer routes every job for a table to the same key — asserted here.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, root = _build(tmp_path, queue=queue)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        for i in range(3):
            source.emit(root, _fs(root / f"e{i}.md"))
        await asyncio.sleep(0.15)
        keys = {key for key, _job in queue.submitted}
        assert keys == {RouteKey("testdb", "col")}
        await loop.stop()

    asyncio.run(_run())


def test_register_then_deregister_starts_then_stops_watching(tmp_path: Path) -> None:
    """start_watching schedules + scans; stop_watching unwatches and drops pending."""

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, _root = _build(tmp_path, queue=queue)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()

        extra = tmp_path / "proj2"
        extra.mkdir()
        _register(ctx.settings, extra.resolve(), "col2")
        await loop.start_watching("col2", extra.resolve())
        assert source.watch_count == 2  # the new tree is now watched
        assert len(queue.jobs(CollectionSyncJob)) == 2  # initial scan for col2

        queue.submitted.clear()
        loop.stop_watching("col2")
        assert source.watch_count == 1  # col2 unscheduled
        source.emit(extra.resolve(), _fs(extra.resolve() / "x.md"))
        await asyncio.sleep(0.1)
        assert queue.submitted == []  # no job after deregister
        await loop.stop()

    asyncio.run(_run())


def test_shed_submit_defers_and_skips_finalize(tmp_path: Path) -> None:
    """A queue-full (503) submit is not finalized — it re-arms, never forgets."""

    async def _run() -> None:
        queue = _RecordingQueue(admit=False)
        ctx, root = _build(tmp_path, queue=queue)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        queue.submitted.clear()
        source.emit(root, _fs(_write(root, "a.md")))
        await asyncio.sleep(0.15)
        # The file job was attempted but shed; NO finalize follows a shed batch,
        # so a full queue never coalesces-and-forgets a still-stale index.
        assert len(queue.jobs(FileIndexJob)) == 1
        assert queue.jobs(CollectionFinalizeJob) == []
        await loop.stop()

    asyncio.run(_run())


def test_raising_queue_never_crashes_the_loop(tmp_path: Path) -> None:
    """A submit that raises is swallowed; the loop keeps handling later events."""

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, root = _build(tmp_path, queue=queue)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        queue.boom = True  # the next submit (from the debounce sink) raises
        source.emit(root, _fs(_write(root, "a.md")))
        await asyncio.sleep(0.1)  # the batch sink raises inside _flush, is caught
        # The loop survived: stop() runs cleanly and the observer is torn down.
        await loop.stop()
        assert source.stopped is True

    asyncio.run(_run())


def test_stop_tears_down_the_source(tmp_path: Path) -> None:
    """stop() stops the observer source and is safe to call once started."""

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, _root = _build(tmp_path, queue=queue)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        await loop.stop()
        assert source.stopped is True

    asyncio.run(_run())


def test_automatic_request_does_not_scan_dormant_checkout(tmp_path: Path) -> None:
    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, active = _build(tmp_path, queue=queue)
        dormant = tmp_path / "dormant"
        plant_repository(dormant)
        (dormant / ".git/HEAD").touch()
        _register(ctx.settings, dormant, "dormant")
        loop = WatchLoop(ctx, source=_FakeSource())
        await loop.start()
        queue.submitted.clear()
        await loop.request_scan(ctx.tasks.begin("automatic-sync"))
        scans = queue.jobs(CollectionSyncJob)
        assert len(scans) == 1
        assert isinstance(scans[0], CollectionSyncJob)
        assert scans[0].resolved_root == active
        assert scans[0].automatic

        queue.submitted.clear()
        await loop.request_scan(ctx.tasks.begin("sync"))
        assert {
            scan.resolved_root
            for scan in queue.jobs(CollectionSyncJob)
            if isinstance(scan, CollectionSyncJob)
        } == {active, dormant}
        await loop.stop()

    asyncio.run(_run())


def test_request_scan_fails_umbrella_when_a_child_is_shed(tmp_path: Path) -> None:
    """An explicit sync whose child scans are shed (503) fails the umbrella task.

    request_scan must reflect the children — a shed/failed child fails the
    umbrella with a count — never report silent success while collections go
    unindexed.
    """

    async def _run() -> None:
        queue = _RecordingQueue(admit=False)  # every submit is shed
        ctx, _root = _build(tmp_path, queue=queue)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        umbrella = ctx.tasks.begin("sync")
        await loop.request_scan(umbrella)
        assert umbrella.status == "failed"
        assert umbrella.results["shed"]  # a non-zero shed-job count
        await loop.stop()

    asyncio.run(_run())


def test_request_scan_reports_per_file_failures(tmp_path: Path) -> None:
    """A scan that completes with failed files fails the umbrella (fix 1).

    A CollectionSyncJob completes even when N files failed to index (it records
    ``failed``/``errors`` in its own state); request_scan must roll those up so
    an explicit ``quarry sync`` never reports silent success.
    """

    async def _run() -> None:
        queue = _RecordingQueue(
            scan_result={"failed": 2, "errors": ["a.md: boom", "b.md: boom"]}
        )
        ctx, _root = _build(tmp_path, queue=queue)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        umbrella = ctx.tasks.begin("sync")
        await loop.request_scan(umbrella)
        assert umbrella.status == "failed"
        assert umbrella.results["failed"] == 2  # aggregated per-file failures
        assert umbrella.results["errors"] == ["a.md: boom", "b.md: boom"]
        await loop.stop()

    asyncio.run(_run())


def test_safety_scan_retries_a_shed_bulk_scan(tmp_path: Path) -> None:
    """A bulk scan shed by a full queue is re-submitted by the reconcile (fix 3)."""

    async def _run() -> None:
        queue = _RecordingQueue(admit=False)  # initial scan is shed on start
        ctx, _root = _build(tmp_path, queue=queue)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        assert queue.jobs(CollectionSyncJob)  # attempted but shed
        queue.submitted.clear()
        queue.admit = True  # queue drained
        await _reconciler(loop).run_once()  # the safety scan retries the shed scan
        assert len(queue.jobs(CollectionSyncJob)) == 1
        await loop.stop()

    asyncio.run(_run())


def test_safety_scan_picks_up_a_collection_registered_after_start(
    tmp_path: Path,
) -> None:
    """A collection registered since start() is watched + scanned by the reconcile.

    Stands in for a sibling database (or collection) created via the CLI while
    the daemon runs.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, _root = _build(tmp_path, queue=queue)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        queue.submitted.clear()
        # register a new collection after start(), then reconcile
        extra = tmp_path / "proj2"
        extra.mkdir()
        _register(ctx.settings, extra.resolve(), "col2")
        await _reconciler(loop).run_once()
        scans = [j for _key, j in queue.submitted if isinstance(j, CollectionSyncJob)]
        assert any(job.collection == "col2" for job in scans)
        assert source.watch_count == 2  # the new tree is now watched
        await loop.stop()

    asyncio.run(_run())


def test_explicit_sync_runs_with_observer_disabled(tmp_path: Path) -> None:
    """`quarry sync` enqueues real scans even when watch_enabled=false (conf-80).

    watch_enabled gates the always-on observer, not on-demand sync: the queue is
    always up.  A disabled loop schedules no trees but must still run an explicit
    sync, not report success while indexing nothing.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, _root = _build(tmp_path, queue=queue, enabled=False)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        assert source.watch_count == 0  # observer disabled: nothing watched
        assert queue.submitted == []  # no initial scan on start when disabled
        umbrella = ctx.tasks.begin("sync")
        await loop.request_scan(umbrella)
        # the registered collection was really scanned, and status is truthful
        assert len(queue.jobs(CollectionSyncJob)) == 1
        assert umbrella.status == "completed"
        assert umbrella.results["collections"] == 1
        await loop.stop()

    asyncio.run(_run())


def test_admitted_then_failed_file_job_is_rescanned(tmp_path: Path) -> None:
    """An admitted per-file job that FAILS at run time is reconciled from disk.

    An admitted job that then fails would otherwise be logged and forgotten. The
    periodic disk-vs-registry reconcile re-scans every registered collection, so
    the failed file's collection is re-synced from disk — never stale-forever.
    """

    async def _run() -> None:
        queue = _RecordingQueue(fail_index=True)  # admitted, then fails at run
        ctx, root = _build(tmp_path, queue=queue)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        queue.submitted.clear()
        source.emit(root, _fs(_write(root, "a.md")))  # live edit -> FileIndexJob
        await asyncio.sleep(0.15)
        assert queue.jobs(FileIndexJob)  # admitted (then failed at run)
        queue.submitted.clear()
        queue.fail_index = False  # the rescan will succeed
        await _reconciler(loop).run_once()  # full disk-vs-registry pass re-scans
        assert len(queue.jobs(CollectionSyncJob)) == 1
        await loop.stop()

    asyncio.run(_run())


def test_reconcile_scans_a_none_handle_tree(tmp_path: Path) -> None:
    """A tree whose schedule() returns None is still reconciled from disk (#6).

    A None handle (inotify ENOSPC / unwatchable) means no live events arrive, so
    the tree must not be treated as "already watched and fresh" — the periodic
    disk-vs-registry reconcile re-scans it regardless of handle state.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, _root = _build(tmp_path, queue=queue)
        source = _FakeSource(null_handle=True)  # schedule() returns no handle
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        assert source.watch_count == 1  # scheduled, but with no observer handle
        queue.submitted.clear()
        await _reconciler(loop).run_once()
        assert len(queue.jobs(CollectionSyncJob)) == 1  # disk-scanned anyway
        await loop.stop()

    asyncio.run(_run())


def test_start_stop_start_rebuilds_a_live_source(tmp_path: Path) -> None:
    """A second start() after stop() rebuilds fresh, live collaborators.

    stop() joins the observer thread (a joined watchdog observer cannot be
    restarted), so it drops the built collaborators; a subsequent start() must
    reconstruct them, not silently reuse a dead observer that watches nothing.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, root = _build(tmp_path, queue=queue)
        loop = WatchLoop(ctx, source=_FakeSource())
        await loop.start()
        await loop.stop()
        # The built collaborators are dropped so a restart can't reuse a joined
        # (dead) observer that would watch nothing.
        assert loop._source is None

        # Restart with a fresh source (production start() builds a new observer);
        # the rebuilt loop must deliver a live edit as a job.
        source = _FakeSource()
        loop._source = source
        await loop.start()
        queue.submitted.clear()
        source.emit(root, _fs(_write(root, "z.md")))
        await asyncio.sleep(0.15)
        assert queue.jobs(FileIndexJob)  # the rebuilt loop is live
        await loop.stop()

    asyncio.run(_run())


def test_start_survives_unreadable_roster_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable quarry_root does not crash boot; the active DB still watches.

    roster_names() iterates quarry_root to find sibling databases; an OSError
    there must fall back to the active database, never bring down daemon boot.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, _root = _build(tmp_path, queue=queue)
        real_iterdir = Path.iterdir

        def boom(self: Path) -> Iterator[Path]:
            if self == ctx.settings.quarry_root:
                msg = "permission denied"
                raise OSError(msg)
            return real_iterdir(self)

        monkeypatch.setattr(Path, "iterdir", boom)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()  # must not raise
        assert source.watch_count == 1  # the active DB's collection still watched
        await loop.stop()

    asyncio.run(_run())


def test_reconcile_drops_a_watch_whose_registration_was_removed(tmp_path: Path) -> None:
    """A registration removed from disk has its watch torn down on reconcile (#2).

    A removed/renamed directory fires no delete event, so without this the
    observer for the gone collection would persist forever.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, _root = _build(tmp_path, queue=queue)  # registers "col"
        extra = tmp_path / "proj2"
        extra.mkdir()
        _register(ctx.settings, extra.resolve(), "col2")
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        assert source.watch_count == 2  # both collections watched

        conn = SyncRegistry(ctx.settings.registry_path)
        try:
            conn.deregister_directory("col2")  # remove col2's registration
        finally:
            conn.close()
        await _reconciler(loop).run_once()
        assert source.watch_count == 1  # col2's observer was torn down
        await loop.stop()

    asyncio.run(_run())


def test_symlink_escaping_the_tree_is_never_submitted(tmp_path: Path) -> None:
    """A symlink whose target escapes the watched root is not indexed (security).

    The cheap observer-thread pre-filter no longer resolves; the authoritative
    symlink-escape check runs post-debounce in the submitter BEFORE any content
    is read.  A symlink pointing outside the tree must produce no FileIndexJob.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, root = _build(tmp_path, queue=queue)
        secret = tmp_path / "outside" / "secret.md"
        secret.parent.mkdir()
        secret.write_text("private", encoding="utf-8")
        escape = root / "escape.md"
        escape.symlink_to(secret)  # target resolves outside the watched root
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        queue.submitted.clear()
        source.emit(root, _fs(escape))  # live edit of the escaping symlink
        await asyncio.sleep(0.15)
        assert not queue.jobs(FileIndexJob)  # rejected before any content read
        await loop.stop()

    asyncio.run(_run())


def _reregister_setup(
    tmp_path: Path, *, queue: _RecordingQueue, collection: str = "docs"
) -> tuple[WatchLoop, DaemonContext, _FakeSource, Path]:
    """Register /root/sub as *collection*; return the loop, ctx, source, /root.

    /root is a strict parent of /root/sub, so registering /root subsumes the
    child.  Same *collection* on both makes it a self-subsume (same-name
    re-registration); a different parent name makes the child a distinct
    subsumed collection.
    """
    data = tmp_path / "data"
    (data / "testdb").mkdir(parents=True, exist_ok=True)
    root = tmp_path / "proj"
    sub = root / "sub"
    sub.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        quarry_root=data,
        lancedb_path=data / "testdb" / "lancedb",
        registry_path=data / "testdb" / "registry.db",
        watch_enabled=True,
        watch_debounce_s=0.03,
        watch_max_delay_s=0.3,
        watch_bulk_threshold=5,
        watch_safety_scan_s=0.0,  # drive _reconcile directly; no background timer
    )
    _register(settings, sub.resolve(), collection)
    ns = SimpleNamespace(
        settings=settings,
        ingest_queue=queue,
        tasks=TaskRegistry(),
        database=_FakeDatabase(),
        database_name="testdb",
    )
    source = _FakeSource()
    loop = WatchLoop(cast("DaemonContext", ns), source=source)
    ns.watch_loop = loop  # RegistrationRoutes reaches ctx.watch_loop
    return loop, cast("DaemonContext", ns), source, root


def test_same_name_reregistration_purges_before_rewatch(tmp_path: Path) -> None:
    """Re-registering "docs" under a wider dir purges old chunks, THEN re-watches.

    directories.collection is UNIQUE, so registering /root as "docs" when
    /root/sub is already "docs" subsumes "docs" itself.  _run_register must purge
    the stale (sub-relative) chunks and only THEN install the parent watch + scan
    — never tear the freshly installed watch down or purge its scan.  Proven by
    the job order (the purge precedes the re-install scan) and the surviving watch.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        loop, ctx, source, root = _reregister_setup(tmp_path, queue=queue)
        await loop.start()
        assert source.watch_count == 1  # /root/sub watched as "docs"
        queue.submitted.clear()

        key = RouteKey("testdb", "docs")
        reg = ctx.tasks.begin("register")
        await RegistrationLifecycle(ctx).run_register(reg, root.resolve(), "docs")
        assert reg.status == "completed"
        assert reg.results["subsumed"] == ["docs"]  # subsumed its own name
        # "docs" is watched again — re-installed at the parent, not torn down.
        assert source.watch_count == 1
        # Job order on "docs": the purge precedes the re-install scan, so the
        # scan's chunks survive (no orphan, no scan-then-purge emptiness).
        docs_jobs = [job for k, job in queue.submitted if k == key]
        purge_idx = next(
            i for i, j in enumerate(docs_jobs) if isinstance(j, CollectionPurgeJob)
        )
        assert any(isinstance(j, CollectionSyncJob) for j in docs_jobs[purge_idx + 1 :])
        await loop.stop()

    asyncio.run(_run())


def test_failed_subsume_purge_is_retried_on_reconcile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A distinct subsumed child's failed purge is retried until reconcile admits it.

    Registering /root as "parent" over /root/sub "child" subsumes "child" (a
    distinct collection that does NOT become live).  Its purge fails on a full
    queue, so it is deferred and re-submitted on the next reconcile; once the
    queue admits it the delete runs and the pending entry clears.
    """
    # A zero admission deadline makes the register-time purge fail immediately.
    monkeypatch.setattr("quarry.daemon.purge_service._PURGE_SUBMIT_DEADLINE_S", 0.0)

    async def _run() -> None:
        queue = _RecordingQueue()
        loop, ctx, _source, root = _reregister_setup(
            tmp_path, queue=queue, collection="child"
        )
        await loop.start()
        child = RouteKey("testdb", "child")
        # The queue is full: registering the parent subsumes "child" but its purge
        # cannot be admitted, so the child is deferred, never silently dropped.
        queue.admit = False
        reg = ctx.tasks.begin("register")
        await RegistrationLifecycle(ctx).run_register(reg, root.resolve(), "parent")
        assert reg.results["subsume_purge_failed"] == ["child"]
        assert loop._submitter is not None
        assert child in _reconciler(loop)._pending_purges
        # The queue drains; the next reconcile re-submits the purge and it lands
        # ("child" is absent from the roster, so the drain purges it).
        queue.admit = True
        queue.submitted.clear()
        await _reconciler(loop).run_once()
        assert not _reconciler(loop)._pending_purges  # retry succeeded, entry cleared
        assert queue.jobs(CollectionPurgeJob)  # a fresh purge was submitted
        await loop.stop()

    asyncio.run(_run())


def test_reconcile_drain_skips_live_collections_and_purges_absent_ones(
    tmp_path: Path,
) -> None:
    """A re-registered (live) collection supersedes its stale deferred purge.

    A same-name re-register can leave a collection both live and in the pending
    set.  The drain must skip a live key — purging it would wipe the re-created
    collection's fresh chunks — while still purging a key absent from the roster.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, _root = _build(tmp_path, queue=queue)  # registers "col" (live)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        assert loop._submitter is not None
        live = RouteKey("testdb", "col")  # registered → live in the roster
        gone = RouteKey("testdb", "gone")  # never registered → absent
        _reconciler(loop).defer_purge(live)
        _reconciler(loop).defer_purge(gone)
        queue.submitted.clear()
        await _reconciler(loop).run_once()
        purged = {k for k, j in queue.submitted if isinstance(j, CollectionPurgeJob)}
        assert live not in purged  # never wipe a live collection
        assert gone in purged  # a genuinely absent orphan is still purged
        assert not _reconciler(loop)._pending_purges  # both resolved
        await loop.stop()

    asyncio.run(_run())


def test_begin_collection_cancels_a_stale_deferred_purge(tmp_path: Path) -> None:
    """Beginning a watch for a collection cancels any stale deferred purge at once.

    Defense-in-depth: a re-registration supersedes an orphan-purge immediately,
    not only at the next reconcile, so a mid-window drain can never wipe it.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, root = _build(tmp_path, queue=queue)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        assert loop._submitter is not None
        extra = RouteKey("testdb", "col")
        _reconciler(loop).defer_purge(extra)
        await loop.start_watching("col", root)  # re-registration makes it live
        assert extra not in _reconciler(loop)._pending_purges  # cancelled at once
        await loop.stop()

    asyncio.run(_run())


def test_register_status_completed_only_after_watch_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A poll never sees 'completed' before the parent watch is installed.

    The terminal status is set at the END of _run_register, so at the instant
    start_watching runs the task is still 'running'.  The old order set
    'completed' first, exposing an unwatched-but-completed window to a client.
    """
    status_at_watch: list[str] = []
    reg_holder: list[TaskState] = []
    original = WatchLoop.start_watching

    async def spy(self: WatchLoop, collection: str, resolved: Path) -> None:
        status_at_watch.append(reg_holder[0].status)
        await original(self, collection, resolved)

    monkeypatch.setattr(WatchLoop, "start_watching", spy)

    async def _run() -> None:
        queue = _RecordingQueue()
        loop, ctx, _source, _root = _reregister_setup(tmp_path, queue=queue)
        await loop.start()
        reg = ctx.tasks.begin("register")
        reg_holder.append(reg)
        fresh = tmp_path / "fresh"  # unrelated tree — a clean register, no subsume
        fresh.mkdir()
        await RegistrationLifecycle(ctx).run_register(reg, fresh.resolve(), "newcol")
        assert status_at_watch == ["running"]  # not completed when the watch installs
        assert reg.status == "completed"  # completed only after the watch is live
        await loop.stop()

    asyncio.run(_run())


def test_partial_reconcile_does_not_tear_down_or_purge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reconcile whose enumeration raises partway drives NO removal actions.

    With `current` only partially built, tearing down `watched - current` or
    draining purges by `current` could destroy a live watch or its chunks — so
    both removal actions wait for a fully-successful enumeration.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, _root = _build(tmp_path, queue=queue)  # registers "col"
        extra = tmp_path / "proj2"
        extra.mkdir()
        _register(ctx.settings, extra.resolve(), "col2")
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        assert source.watch_count == 2  # both collections watched
        assert loop._submitter is not None
        gone = RouteKey("testdb", "gone")
        _reconciler(loop).defer_purge(gone)  # an absent orphan awaiting purge
        queue.submitted.clear()

        # Enumeration now raises → the reconcile cannot complete.
        def boom(self: WatchRoster, name: str) -> list[tuple[str, Path]]:
            raise OSError("registry read failed")

        monkeypatch.setattr(WatchRoster, "registrations", boom)
        await _reconciler(loop).run_once()
        # No live watch torn down; no purge drained this cycle.
        assert source.watch_count == 2
        assert gone in _reconciler(loop)._pending_purges
        assert not queue.jobs(CollectionPurgeJob)
        await loop.stop()

    asyncio.run(_run())


def test_failed_deregister_purge_is_retried_on_reconcile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deregister-purge the full queue rejects is deferred and retried.

    Symmetric with the subsume path (the z-spec I2 fix): without the deferral a
    shed deregister-purge would orphan the collection's chunks with no backstop —
    its registry rows are gone, so a plain reconcile would never revisit it.
    """
    monkeypatch.setattr("quarry.daemon.purge_service._PURGE_SUBMIT_DEADLINE_S", 0.0)

    async def _run() -> None:
        queue = _RecordingQueue()
        loop, ctx, _source, _root = _reregister_setup(
            tmp_path, queue=queue, collection="col"
        )
        await loop.start()
        assert loop._submitter is not None
        col = RouteKey("testdb", "col")
        # Deregister "col": the registry rows are removed, then the purge sheds.
        conn = SyncRegistry(ctx.settings.registry_path)
        try:
            conn.deregister_directory("col")
        finally:
            conn.close()
        queue.admit = False
        purge_state = ctx.tasks.begin("deregister")
        purge_state.record({"deleted_chunks": 0})
        await RegistrationLifecycle(ctx).run_purge(purge_state, "col")
        assert purge_state.status == "failed"
        assert col in _reconciler(loop)._pending_purges  # deferred, not orphaned
        # The queue drains; the next reconcile re-submits the purge ("col" is
        # absent from the roster, so the drain purges it).
        queue.admit = True
        queue.submitted.clear()
        await _reconciler(loop).run_once()
        assert col not in _reconciler(loop)._pending_purges
        assert queue.jobs(CollectionPurgeJob)
        await loop.stop()

    asyncio.run(_run())


def test_self_subsume_with_shed_purge_stays_live_and_unqueued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A same-name re-register whose subsume-purge sheds keeps the parent live.

    The compound path: re-registering "docs" to a wider root while the queue is
    full sheds the subsume-purge, but discard-on-begin supersedes the stale
    purge — so the now-live parent is watched and NOT queued for a purge that
    would wipe its fresh chunks.
    """
    monkeypatch.setattr("quarry.daemon.purge_service._PURGE_SUBMIT_DEADLINE_S", 0.0)

    async def _run() -> None:
        queue = _RecordingQueue()
        loop, ctx, source, root = _reregister_setup(tmp_path, queue=queue)  # "docs"
        await loop.start()
        assert source.watch_count == 1
        key = RouteKey("testdb", "docs")
        queue.admit = False  # the subsume-purge will shed
        reg = ctx.tasks.begin("register")
        await RegistrationLifecycle(ctx).run_register(reg, root.resolve(), "docs")
        assert loop._submitter is not None
        # discard-on-begin fired: the now-live parent is not queued for a purge.
        assert key not in _reconciler(loop)._pending_purges
        assert source.watch_count == 1  # and it is watched
        assert reg.status == "completed"
        await loop.stop()

    asyncio.run(_run())


def test_reconcile_drain_reshed_keeps_pending(tmp_path: Path) -> None:
    """A drain re-submission that is itself shed keeps the orphan pending.

    The queue is still full when the reconcile drain retries, so the purge sheds
    again; the entry must survive in the pending set for the next cycle (I2 stays
    satisfied — the orphan stays tracked, never lost).
    """

    async def _run() -> None:
        queue = _RecordingQueue(admit=False)  # full throughout
        ctx, _root = _build(tmp_path, queue=queue)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        assert loop._submitter is not None
        gone = RouteKey("testdb", "gone")
        _reconciler(loop).defer_purge(gone)
        await _reconciler(loop).run_once()  # drain re-submits, but the full queue sheds
        assert gone in _reconciler(loop)._pending_purges  # survives the next cycle
        await loop.stop()

    asyncio.run(_run())


def _seed_registration(settings: Settings, directory: str, collection: str) -> None:
    """Insert a registry row directly, bypassing register_directory's disk check.

    A temp root like ``/private/tmp`` does not exist on the Linux CI runner, so
    ``register_directory`` would raise ``FileNotFoundError`` before the guard is
    ever exercised.  The guard must refuse a temp root regardless of whether the
    OS directory exists, so the row is seeded without the existence validation —
    modelling a stale registry entry the daemon meets on restart.
    """
    SyncRegistry(settings.registry_path).close()  # ensure the schema exists
    conn = sqlite3.connect(settings.registry_path)
    try:
        conn.execute(
            "INSERT INTO directories (directory, collection, registered_at) "
            "VALUES (?, ?, ?)",
            (directory, collection, "2026-01-01T00:00:00+00:00"),
        )
        conn.commit()
    finally:
        conn.close()


def _build_with_root(
    tmp_path: Path, *, queue: _RecordingQueue, root: Path, collection: str
) -> DaemonContext:
    """Build a fake daemon context with *root* pre-registered under *collection*.

    Models an ENTRY ALREADY IN THE REGISTRY (the operator's stale ``/private/tmp``)
    so a restart's ``start()`` must refuse to watch it — not merely reject a new
    registration.  The row is seeded directly so the test never depends on the
    temp directory existing on the runner (portable across macOS and Linux CI).
    """
    data = tmp_path / "data"
    (data / "testdb").mkdir(parents=True)
    settings = Settings(
        quarry_root=data,
        lancedb_path=data / "testdb" / "lancedb",
        registry_path=data / "testdb" / "registry.db",
        watch_enabled=True,
        watch_debounce_s=0.03,
        watch_max_delay_s=0.3,
        watch_bulk_threshold=5,
        watch_safety_scan_s=0.0,
    )
    _seed_registration(settings, str(root), collection)
    ctx = SimpleNamespace(
        settings=settings,
        ingest_queue=queue,
        tasks=TaskRegistry(),
        database=_FakeDatabase(),
        database_name="testdb",
    )
    return cast("DaemonContext", ctx)


def test_registered_system_temp_root_is_never_watched_on_restart(
    tmp_path: Path,
) -> None:
    """A registry entry for /private/tmp is refused at start (restart-safe).

    The operator's real registry holds ``/private/tmp``; on restart the daemon
    must refuse to WATCH it, or it OCR-storms everything the OS drops in temp.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx = _build_with_root(
            tmp_path, queue=queue, root=Path("/private/tmp"), collection="systmp"
        )
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        assert source.watch_count == 0  # the OS-temp tree is never observed
        assert queue.submitted == []  # no scan, no finalize for a temp root
        await loop.stop()

    asyncio.run(_run())


def test_registered_repo_scratch_root_is_never_watched(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Refuse repo scratch at startup without logging the path or collection."""

    async def _run() -> None:
        plant_repository(tmp_path)  # mark tmp_path as a git repo root
        private_name = "scratch-user@example.test"
        scratch_root = tmp_path / ".tmp" / private_name / "docs"
        scratch_root.mkdir(parents=True)
        queue = _RecordingQueue()
        ctx = _build_with_root(
            tmp_path, queue=queue, root=scratch_root.resolve(), collection=private_name
        )
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        assert source.watch_count == 0
        assert queue.submitted == []
        await loop.stop()

    logger_name = "quarry.daemon.watch_loop"
    with caplog.at_level(logging.INFO, logger=logger_name):
        asyncio.run(_run())
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == logger_name and record.levelno == logging.INFO
    ] == ["watch: skipping temp/scratch root"]


def test_burst_on_registered_temp_root_produces_no_work(tmp_path: Path) -> None:
    """A churn storm on a refused temp root fans out to zero queue jobs.

    Bounded work for a refused tree is zero: the observer never watches it, so a
    fixture burst cannot fan out to a full OCR+embed per file per event.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        root = Path("/private/tmp")
        ctx = _build_with_root(tmp_path, queue=queue, root=root, collection="systmp")
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        queue.submitted.clear()
        for i in range(20):  # a churn storm on the refused tree
            source.emit(root, _fs(root / f"scan{i}.png"))
        await asyncio.sleep(0.15)
        assert queue.submitted == []  # bounded == zero: nothing enqueued
        await loop.stop()

    asyncio.run(_run())


def test_reconcile_skips_a_registered_temp_root(tmp_path: Path) -> None:
    """The periodic reconcile never enumerates or re-scans a temp root."""

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx = _build_with_root(
            tmp_path, queue=queue, root=Path("/private/tmp"), collection="systmp"
        )
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        queue.submitted.clear()
        await _reconciler(loop).run_once()
        assert queue.submitted == []  # the temp root is not enumerated for scan
        assert source.watch_count == 0
        await loop.stop()

    asyncio.run(_run())


def test_request_scan_skips_a_registered_temp_root(tmp_path: Path) -> None:
    """An on-demand `quarry sync` (request_scan) never scans a registered temp root.

    request_scan submits per-registration scans directly, NOT through
    _begin_collection, so the guard must also fire in _submit_all_scans — else a
    manual sync would OCR-storm a stale /private/tmp entry the live watch refuses.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx = _build_with_root(
            tmp_path, queue=queue, root=Path("/private/tmp"), collection="systmp"
        )
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        queue.submitted.clear()
        umbrella = ctx.tasks.begin("sync")
        await loop.request_scan(umbrella)
        assert queue.submitted == []  # refused root → zero scan/finalize jobs
        assert umbrella.status == "completed"  # no children → truthful success
        await loop.stop()

    asyncio.run(_run())


def test_request_scan_follows_a_registered_root_replaced_by_a_symlink(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, root = _build(tmp_path, queue=queue)
        loop = WatchLoop(ctx, source=_FakeSource())
        await loop.start()
        try:
            queue.submitted.clear()
            moved = root.with_name("moved")
            root.rename(moved)
            root.symlink_to(moved, target_is_directory=True)

            umbrella = ctx.tasks.begin("sync")
            await loop.request_scan(umbrella)
            assert umbrella.status == "completed"
            scans = queue.jobs(CollectionSyncJob)
            assert len(scans) == 1
            scan = scans[0]
            assert isinstance(scan, CollectionSyncJob)
            assert scan.resolved_root == moved.resolve()
            assert not scan.automatic
        finally:
            await loop.stop()

    asyncio.run(_run())


def test_request_scan_skips_an_unresolvable_root(tmp_path: Path) -> None:
    """A registration whose resolve() raises (ELOOP) is skipped, not fatal.

    ``root.resolve()`` can raise (symlink loop, permission).  An on-demand sync
    must skip that one bad registration and scan the good ones, never crash the
    whole request_scan.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        good = tmp_path / "good"
        bad = tmp_path / "bad"
        good.mkdir()
        bad.mkdir()
        ctx = _build_with_root(tmp_path, queue=queue, root=good, collection="good")
        _seed_registration(ctx.settings, str(bad), "bad")
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()  # bad resolves fine here; the loop starts cleanly
        queue.submitted.clear()

        real_resolve = Path.resolve

        def _resolve(self: Path, *, strict: bool = False) -> Path:
            if self == bad:
                msg = "ELOOP: too many symbolic links"
                raise OSError(msg)
            return real_resolve(self, strict=strict)

        umbrella = ctx.tasks.begin("sync")
        with patch.object(Path, "resolve", _resolve):
            await loop.request_scan(umbrella)  # must NOT raise

        scanned = {
            job.collection
            for _key, job in queue.submitted
            if isinstance(job, CollectionSyncJob)
        }
        assert "good" in scanned  # the resolvable root is scanned
        assert "bad" not in scanned  # the ELOOP root is skipped, not fatal
        assert umbrella.status == "completed"
        await loop.stop()

    asyncio.run(_run())


def test_reconcile_finalizes_each_database_once_not_once_per_collection(
    tmp_path: Path,
) -> None:
    """A reconcile sweep over N collections submits ONE finalize, not N.

    A finalize is table-wide — it compacts the database's chunks table and
    rebuilds the whole FTS index, every collection's rows included.  Submitting
    one per collection therefore does the identical table-wide work N times per
    sweep, which is what the operator's log showed: bursts of six back-to-back
    optimize+rebuild pairs, one per registered collection, every safety scan.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, root = _build(tmp_path, queue=queue)  # registers "col"
        for extra in ("col2", "col3"):
            sibling = root.parent / extra
            sibling.mkdir()
            _register(ctx.settings, sibling.resolve(), extra)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        queue.submitted.clear()
        await _reconciler(loop).run_once()
        # Every collection is rescanned...
        assert len(queue.jobs(CollectionSyncJob)) == 3
        # ...but the table-wide finalize runs once for the one database.
        assert len(queue.jobs(CollectionFinalizeJob)) == 1
        await loop.stop()

    asyncio.run(_run())


def _blocking_stop(release: threading.Event) -> Callable[[_FakeSource], None]:
    """Return a ``stop`` that joins its observer thread only when released."""

    def stop(source: _FakeSource) -> None:
        release.wait(timeout=10)
        source.stopped = True

    return stop


def _is_torn_down(loop: WatchLoop) -> bool:
    return loop._roster is None and loop._source is None and loop._dispatcher is None


def test_stop_drops_its_collaborators_even_when_the_roster_teardown_fails(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        ctx, _root = _build(tmp_path, queue=_RecordingQueue())
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        assert loop._roster is not None

        with (
            patch.object(
                WatchRoster, "unwatch_all", side_effect=RuntimeError("unwatch failed")
            ),
            pytest.raises(RuntimeError),
        ):
            await loop.stop()

        assert _is_torn_down(loop)  # a later start() rebuilds cleanly
        assert source.stopped is True  # and the observer was still joined

    asyncio.run(_run())


def test_a_cancel_during_the_observer_join_still_tears_down_and_says_so(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def _run() -> None:
        ctx, _root = _build(tmp_path, queue=_RecordingQueue())
        source = _FakeSource()
        release = threading.Event()
        loop = WatchLoop(ctx, source=source)
        await loop.start()

        with (
            patch.object(_FakeSource, "stop", _blocking_stop(release)),
            caplog.at_level(logging.WARNING, logger="quarry.daemon.watch_stop"),
        ):
            stopping = asyncio.create_task(loop.stop())
            await asyncio.sleep(0.1)  # in the observer join
            stopping.cancel()
            with pytest.raises(asyncio.CancelledError):
                await stopping

            assert _is_torn_down(loop)
            assert "joining the observer was in progress" in caplog.text
            release.set()
            await asyncio.sleep(0.2)
            assert source.stopped is True  # the shielded join ran to the end

    asyncio.run(_run())


def test_a_cancel_while_the_safety_task_retires_is_not_swallowed(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        ctx, _root = _build(tmp_path, queue=_RecordingQueue())
        loop = WatchLoop(ctx, source=_FakeSource())
        await loop.start()
        release = asyncio.Event()

        async def slow_to_retire() -> None:
            while not release.is_set():
                try:
                    await asyncio.sleep(0.05)
                except asyncio.CancelledError:
                    continue  # takes its time to retire

        assert loop._safety_task is not None
        loop._safety_task.cancel()
        await asyncio.wait({loop._safety_task})
        loop._safety_task = asyncio.ensure_future(slow_to_retire())
        stopping = asyncio.create_task(loop.stop())
        await asyncio.sleep(0.1)
        stopping.cancel()

        with pytest.raises(asyncio.CancelledError):
            await stopping  # the teardown's own cancel gets through

        assert _is_torn_down(loop)
        release.set()
        await asyncio.sleep(0.1)

    asyncio.run(_run())


def test_a_failed_safety_pass_is_logged_and_retried(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def _run() -> None:
        ctx, _root = _build(tmp_path, queue=_RecordingQueue(), safety_scan_s=0.05)
        loop = WatchLoop(ctx, source=_FakeSource())

        recovered = asyncio.Event()
        attempts = 0

        async def boom(_self: WatchReconciler) -> bool:
            nonlocal attempts
            attempts += 1
            if attempts > 1:
                recovered.set()
                return True
            msg = "reconcile secret detail"
            raise RuntimeError(msg)

        with (
            patch.object(WatchReconciler, "run_once", boom),
            caplog.at_level(logging.ERROR),
        ):
            await loop.start()
            try:
                await asyncio.wait_for(recovered.wait(), timeout=3)
            finally:
                await loop.stop()
            assert "safety reconcile failed" in caplog.text
            assert "RuntimeError" in caplog.text
            assert "reconcile secret detail" not in caplog.text

    asyncio.run(_run())


def test_each_cleanup_failure_in_stop_is_logged_where_it_happens(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def _run() -> None:
        ctx, _root = _build(tmp_path, queue=_RecordingQueue())
        loop = WatchLoop(ctx, source=_FakeSource())
        await loop.start()

        with (
            patch.object(
                WatchRoster, "unwatch_all", side_effect=RuntimeError("unwatch failed")
            ),
            patch.object(
                WatchRoster, "close", side_effect=OSError(errno.EIO, "close failed")
            ),
            caplog.at_level(logging.ERROR, logger="quarry.daemon.watch_stop"),
            pytest.raises(RuntimeError),
        ):
            await loop.stop()

        assert "watch: unwatching the roster failed" in caplog.text
        assert "watch: closing the roster failed" in caplog.text
        assert _is_torn_down(loop)

    asyncio.run(_run())


def test_a_stop_between_the_none_check_and_the_feed_never_raises(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        ctx, root = _build(tmp_path, queue=_RecordingQueue())
        loop = WatchLoop(ctx, source=_FakeSource())
        await loop.start()
        key = RouteKey(ctx.database_name, "col")
        real = WatchRoster.resolved_root

        def stop_lands_here(self: WatchRoster, which: RouteKey) -> Path | None:
            found = real(self, which)
            # stop() on the loop thread nulls everything after the None check.
            loop._loop = loop._dispatcher = loop._roster = None
            return found

        with patch.object(WatchRoster, "resolved_root", stop_lands_here):
            loop._on_fs_event(key, FsEvent(root / "a.md", deleted=False))

    asyncio.run(_run())


def _ignored_dir(root: Path) -> Path:
    """Create a ``.gitignore``d directory under *root* and return it."""
    (root / ".gitignore").write_text("scratch/\n")
    scratch = root / "scratch"
    scratch.mkdir()
    return scratch


def test_batch_with_every_path_filtered_out_requests_no_finalize(
    tmp_path: Path,
) -> None:
    """A batch the post-debounce filter rejects entirely submits no job at all.

    Edits under a gitignored directory pass the watcher's dot-segment and
    suffix pre-filters and form a batch; with nothing indexed or deleted, a
    finalize would rewrite the table for no change.
    """

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, root = _build(tmp_path, queue=queue, optimize_interval=0.0)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        queue.submitted.clear()
        scratch = _ignored_dir(root)
        source.emit(root, _fs(_write(scratch, "a.md")))
        source.emit(root, _fs(root / "gone.bin", deleted=True))
        await asyncio.sleep(0.15)
        assert queue.submitted == []
        await loop.stop()

    asyncio.run(_run())


@pytest.mark.parametrize(
    "marker",
    [".punt-labs/quarry/opt-out", ".punt-labs/local/quarry/disabled"],
)
def test_parent_watch_skips_disabled_child_deltas(tmp_path: Path, marker: str) -> None:
    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, root = _build(tmp_path, queue=queue)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        queue.submitted.clear()
        child = root / "child"
        marker_path = child / marker
        marker_path.parent.mkdir(parents=True)
        marker_path.touch()
        source.emit(root, _fs(_write(child, "changed.md")))
        source.emit(root, _fs(child / "gone.md", deleted=True))
        source.emit(root, _fs(_write(root, "allowed.md")))
        await asyncio.sleep(0.15)
        assert queue.jobs(DocumentDeleteJob) == []
        assert [
            job.path.name for _, job in queue.submitted if isinstance(job, FileIndexJob)
        ] == ["allowed.md"]
        await loop.stop()

    asyncio.run(_run())


def test_batch_with_an_index_job_requests_exactly_one_finalize(
    tmp_path: Path,
) -> None:
    """A batch that submits an index job is followed by one finalize."""

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, root = _build(tmp_path, queue=queue, optimize_interval=0.0)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        queue.submitted.clear()
        scratch = _ignored_dir(root)
        source.emit(root, _fs(_write(scratch, "ignored.md")))
        source.emit(root, _fs(_write(root, "kept.md")))
        await asyncio.sleep(0.15)
        assert len(queue.jobs(FileIndexJob)) == 1
        assert len(queue.jobs(CollectionFinalizeJob)) == 1
        await loop.stop()

    asyncio.run(_run())


def test_batch_with_only_a_delete_requests_exactly_one_finalize(
    tmp_path: Path,
) -> None:
    """A batch that submits only a delete job is followed by one finalize."""

    async def _run() -> None:
        queue = _RecordingQueue()
        ctx, root = _build(tmp_path, queue=queue, optimize_interval=0.0)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        queue.submitted.clear()
        source.emit(root, _fs(root / "gone.md", deleted=True))
        await asyncio.sleep(0.15)
        assert len(queue.jobs(DocumentDeleteJob)) == 1
        assert queue.jobs(FileIndexJob) == []
        assert len(queue.jobs(CollectionFinalizeJob)) == 1
        await loop.stop()

    asyncio.run(_run())


def test_shed_batch_with_a_filtered_path_still_skips_finalize(
    tmp_path: Path,
) -> None:
    """The shed path is unchanged: a failed submit re-arms and never finalizes."""

    async def _run() -> None:
        queue = _RecordingQueue(admit=False)
        ctx, root = _build(tmp_path, queue=queue, optimize_interval=0.0)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        queue.submitted.clear()
        scratch = _ignored_dir(root)
        source.emit(root, _fs(_write(scratch, "ignored.md")))
        source.emit(root, _fs(_write(root, "kept.md")))
        await asyncio.sleep(0.15)
        assert len(queue.jobs(FileIndexJob)) >= 1
        assert queue.jobs(CollectionFinalizeJob) == []
        await loop.stop()

    asyncio.run(_run())


def test_partly_shed_batch_finalizes_once_and_rearms_the_shed_event(
    tmp_path: Path,
) -> None:
    """One admitted job and one shed job: finalize the admitted, re-arm the shed."""

    async def _run() -> None:
        queue = _RecordingQueue(index_limit=1)
        ctx, root = _build(tmp_path, queue=queue, optimize_interval=0.0)
        source = _FakeSource()
        loop = WatchLoop(ctx, source=source)
        await loop.start()
        queue.submitted.clear()
        source.emit(root, _fs(_write(root, "a.md")))
        source.emit(root, _fs(_write(root, "b.md")))
        await asyncio.sleep(0.5)
        assert queue.admitted_index == 1
        assert len(queue.jobs(CollectionFinalizeJob)) == 1
        # The shed file is re-fed through the debouncer for another attempt.
        assert len(queue.jobs(FileIndexJob)) > 2
        await loop.stop()

    with patch("quarry.daemon.shed_rearm._BACKOFF_BASE_S", 0.02):
        asyncio.run(_run())
