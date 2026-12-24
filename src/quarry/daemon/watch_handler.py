"""Translate watchdog events into Quarry file changes."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Self, final

from watchdog.events import FileMovedEvent, FileSystemEvent, FileSystemEventHandler

from quarry.daemon.fs_events import FsEvent
from quarry.ingestion.pipeline import SUPPORTED_EXTENSIONS

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)


@final
class WatchdogHandler(FileSystemEventHandler):
    """Translate watchdog events into :class:`FsEvent` and forward them.

    A rename arrives as a ``FileMovedEvent``; it is delivered as a deletion of
    the source path and a modify of the destination path so the debouncer routes
    each half correctly.  Directory events are ignored — the loop indexes files,
    and directory-level pruning (Linux) or the post-debounce filter (elsewhere)
    already decides what is watched at all.
    """

    __slots__ = ("_on_event",)

    _on_event: Callable[[FsEvent], None]

    def __new__(cls, on_event: Callable[[FsEvent], None]) -> Self:
        """Bind this subscription's event callback."""
        self = super().__new__(cls)
        self._on_event = on_event
        return self

    def on_any_event(self, event: FileSystemEvent) -> None:
        """Forward one file event; never propagate into the observer thread."""
        if event.is_directory:
            return
        try:
            if isinstance(event, FileMovedEvent):
                self._emit(event.src_path, deleted=True)
                self._emit(event.dest_path, deleted=False)
            elif event.event_type == "deleted":
                self._emit(event.src_path, deleted=True)
            elif event.event_type in {"created", "modified"}:
                self._emit(event.src_path, deleted=False)
        except Exception:
            logger.exception("watch: event handler failed for %r", event)

    def _emit(self, raw_path: str | bytes, *, deleted: bool) -> None:
        """Forward a supported-suffix path as an :class:`FsEvent` (cheap pre-filter).

        Filtering by suffix here, on the observer thread, keeps unsupported-file
        churn out of the debouncer; the authoritative resolve/ignore filter runs
        post-debounce in the submitter.
        """
        path = Path(raw_path.decode() if isinstance(raw_path, bytes) else raw_path)
        if path.suffix.lower() in SUPPORTED_EXTENSIONS:
            self._on_event(FsEvent(path, deleted=deleted))
