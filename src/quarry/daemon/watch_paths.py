"""Resolve registration roots and enforce the automatic-watch policy."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, final

from quarry.daemon.route_key import RouteKey
from quarry.daemon.scan_sweep import ScanSweep
from quarry.daemon.watch_roots import WatchRoots
from quarry.redacted_failure import RedactedFailure
from quarry.scratch_paths import ScratchGuard

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from quarry.daemon.debounce import DebouncedDispatcher, FlushBatch
    from quarry.daemon.fs_events import FsEvent
    from quarry.daemon.watch_roster import WatchRoster
    from quarry.daemon.watch_submit import WatchSubmitter

_logger = logging.getLogger(__name__)


@final
class WatchPaths:
    """Use one path policy for watch admission, rescans, and event delivery."""

    __slots__ = ()

    @staticmethod
    def resolve(
        root: Path, collection: str, logger: logging.Logger, *, automatic: bool = True
    ) -> WatchRoots | None:
        """Refuse unresolvable and scratch roots; allow explicit sync while off."""
        try:
            resolved = root.resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning(
                "watch: skipping unresolvable root %s (%s): %s", root, collection, exc
            )
            return None
        # SyncRegistry stores canonical paths. A different target now means a
        # symlink appeared since registration. Only explicit sync follows it.
        if automatic and resolved != root:
            logger.warning("watch: refusing redirected registration")
            return None
        if ScratchGuard().refuses_root(resolved):
            logger.info("watch: skipping temp/scratch root")
            return None
        return WatchRoots.plan(resolved, automatic=automatic)

    @staticmethod
    async def plan_roster(
        roster: WatchRoster, logger: logging.Logger
    ) -> dict[RouteKey, WatchRoots | None] | None:
        """Discard plans if registration membership changes during discovery."""
        names, complete = roster.roster_names()
        if not complete:
            return None
        snapshot: dict[str, list[tuple[str, Path]]] = {}
        for name in names:
            roster.ensure_database(name)
            snapshot[name] = roster.registrations(name)
        plans = await asyncio.to_thread(WatchPaths._plan_snapshot, snapshot, logger)
        current, complete = roster.roster_names()
        return (
            plans
            if complete
            and names == current
            and snapshot == {name: roster.registrations(name) for name in current}
            else None
        )

    @staticmethod
    async def start(
        roster: WatchRoster,
        begin: Callable[[RouteKey, WatchRoots], None],
        logger: logging.Logger,
    ) -> bool:
        """Install missing plans, allowing healthy databases to start independently."""
        names, complete = roster.roster_names()
        for name in names:
            try:
                roster.ensure_database(name)
                registrations = roster.registrations(name)
                plans = await asyncio.to_thread(
                    WatchPaths._plan_snapshot, {name: registrations}, logger
                )
                if roster.registrations(name) != registrations:
                    complete = False
                    continue
                for key, roots in plans.items():
                    if roots is not None and roster.roots(key) != roots:
                        begin(key, roots)
            except Exception as exc:
                complete = False
                logger.warning(
                    "watch: database startup failed; retrying",
                    exc_info=RedactedFailure.of(exc),
                )
        return complete

    @staticmethod
    async def plan_current(
        roster: WatchRoster | None, key: RouteKey, root: Path, logger: logging.Logger
    ) -> WatchRoots | None:
        """Plan an initial watch only while its registration still exists."""
        if roster is None:
            return None
        resolved = await asyncio.to_thread(
            WatchPaths.resolve, root, key.collection, logger
        )
        # A local refusal needs no registry confirmation, even during an outage.
        if resolved is None:
            return None
        return (
            resolved
            if (key.collection, root) in roster.registrations(key.database)
            else None
        )

    @staticmethod
    def _plan_snapshot(
        snapshot: dict[str, list[tuple[str, Path]]],
        logger: logging.Logger,
        *,
        automatic: bool = True,
    ) -> dict[RouteKey, WatchRoots | None]:
        return {
            RouteKey(name, collection): WatchPaths.resolve(
                root, collection, logger, automatic=automatic
            )
            for name, registrations in snapshot.items()
            for collection, root in registrations
        }

    @staticmethod
    async def sweep(
        submitter: WatchSubmitter,
        roster: WatchRoster,
        database: str,
        *,
        automatic: bool,
    ) -> ScanSweep:
        """Queue scans under the requested activation policy."""
        sweep = ScanSweep(submitter)
        roster.ensure_database(database)
        registrations = roster.registrations(database)
        plans = await asyncio.to_thread(
            WatchPaths._plan_snapshot,
            {database: registrations},
            _logger,
            automatic=automatic,
        )
        current = dict(roster.registrations(database))
        for collection, root in registrations:
            key = RouteKey(database, collection)
            resolved = plans[key]
            if resolved is not None and current.get(collection) == root:
                sweep.add(key, resolved.scan_request())
        return sweep

    @staticmethod
    def marshal(
        loop: asyncio.AbstractEventLoop,
        dispatcher: DebouncedDispatcher,
        root: Path | None,
        key: RouteKey,
        event: FsEvent,
        logger: logging.Logger,
    ) -> None:
        """Filter events lexically, then hand off to the event-loop thread."""
        if root is None or WatchPaths._hidden(root, event.path):
            return
        try:
            loop.call_soon_threadsafe(dispatcher.feed, key, event)
        except RuntimeError as exc:
            logger.debug("watch: dropped event after loop close: %s", exc)

    @staticmethod
    def _hidden(root: Path, path: Path) -> bool:
        try:
            relative = path.relative_to(root)
        except ValueError:
            return True
        return any(part.startswith(".") for part in relative.parts)

    @staticmethod
    def dispatch(
        roster: WatchRoster,
        submit: Callable[[FlushBatch], None],
        teardown: Callable[[RouteKey], None],
        batch: FlushBatch,
    ) -> None:
        """Recheck effective state at flush time before submitting queued events."""
        roots = roster.roots(batch.key)
        if roots is not None and roots.still_watchable():
            submit(batch)
        else:
            teardown(batch.key)
