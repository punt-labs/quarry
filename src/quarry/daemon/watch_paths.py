"""Resolve registration roots and enforce the automatic-watch policy."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, final

from quarry.daemon.route_key import RouteKey
from quarry.daemon.scan_sweep import ScanSweep
from quarry.daemon.watch_roots import WatchRoots
from quarry.scratch_paths import ScratchGuard

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Callable, Iterable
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
        if ScratchGuard().refuses_root(resolved):
            logger.info("watch: skipping temp/scratch root")
            return None
        return WatchRoots.plan(resolved, automatic=automatic)

    @staticmethod
    def sweep(
        submitter: WatchSubmitter,
        database: str,
        registrations: Iterable[tuple[str, Path]],
        *,
        automatic: bool,
    ) -> ScanSweep:
        """Queue scans under the requested activation policy."""
        sweep = ScanSweep(submitter)
        for collection, root in registrations:
            resolved = WatchPaths.resolve(
                root, collection, _logger, automatic=automatic
            )
            if resolved is not None:
                sweep.add(
                    RouteKey(database, collection),
                    resolved.scan_request(),
                )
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
