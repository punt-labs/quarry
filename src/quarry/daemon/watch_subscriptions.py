"""Translate watchdog events and manage independent observer subscriptions."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Self, final

from watchdog.events import FileMovedEvent, FileSystemEvent, FileSystemEventHandler

from quarry.daemon.fs_events import FsEvent
from quarry.ingestion.pipeline import SUPPORTED_EXTENSIONS

if TYPE_CHECKING:
    from collections.abc import Callable

    from watchdog.observers.api import BaseObserver, ObservedWatch

logger = logging.getLogger(__name__)


@final
class _WatchdogHandler(FileSystemEventHandler):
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


@final
class WatchSubscriptions:
    """Keep each callback independent even when watchdog shares one emitter."""

    __slots__ = ("_counts", "_handles", "_observer")

    _observer: BaseObserver
    _handles: dict[object, tuple[ObservedWatch, _WatchdogHandler]]
    _counts: dict[ObservedWatch, int]

    def __new__(cls, observer: BaseObserver) -> Self:
        """Bind callback ownership to the source's observer."""
        self = super().__new__(cls)
        self._observer = observer
        self._handles = {}
        self._counts = {}
        return self

    def schedule(self, root: Path, on_event: Callable[[FsEvent], None]) -> object:
        """Return a handle unique to this subscription, not to its tree."""
        handler = _WatchdogHandler(on_event)
        watch = self._observer.schedule(handler, str(root), recursive=True)
        self._counts[watch] = self._counts.get(watch, 0) + 1
        self._handles[handler] = watch, handler
        return handler

    def unschedule(self, handle: object | None) -> None:
        """Remove the callback; tear down the emitter only for its last owner."""
        registration = self._handles.pop(handle, None)
        if registration is None:
            return
        watch, handler = registration
        if self._counts[watch] == 1:
            self._observer.unschedule(watch)
            del self._counts[watch]
        else:
            self._observer.remove_handler_for_watch(handler, watch)
            self._counts[watch] -= 1

    def is_alive(self, handle: object | None) -> bool:
        """Find the live emitter for this subscription, if it still exists."""
        registration = self._handles.get(handle)
        if registration is None:
            return False
        watch, _ = registration
        return any(
            emitter.watch == watch and emitter.is_alive()
            for emitter in self._observer.emitters
        )
