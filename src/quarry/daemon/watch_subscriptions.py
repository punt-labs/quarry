"""Manage independent subscriptions to shared watchdog emitters."""

from __future__ import annotations

from contextlib import suppress
from threading import Thread
from typing import TYPE_CHECKING, Self, final

from watchdog.observers.api import ObservedWatch

from quarry.daemon.watch_handler import WatchdogHandler

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from watchdog.observers.api import BaseObserver, EventEmitter

    from quarry.daemon.fs_events import FsEvent


@final
class WatchSubscriptions:
    """Keep each callback independent even when watchdog shares one emitter."""

    __slots__ = ("_handles", "_observer", "_owners")

    _observer: BaseObserver
    _handles: dict[object, EventEmitter]
    _owners: dict[ObservedWatch, set[WatchdogHandler]]

    def __new__(cls, observer: BaseObserver) -> Self:
        """Bind callback ownership to the source's observer."""
        self = super().__new__(cls)
        self._observer = observer
        self._handles = {}
        self._owners = {}
        return self

    def schedule(self, root: Path, on_event: Callable[[FsEvent], None]) -> object:
        """Return a handle unique to this subscription, not to its tree."""
        handler = WatchdogHandler(on_event)
        watch = ObservedWatch(str(root), recursive=True)
        self._retire_dead(watch)
        try:
            self._observer.schedule(handler, str(root), recursive=True)
        except Exception:
            # Watchdog installs the callback before starting the emitter. Never
            # let a subsequent successful attempt revive an unowned callback.
            with suppress(KeyError):
                self._observer.remove_handler_for_watch(handler, watch)
            raise
        self._handles[handler] = next(
            emitter for emitter in self._observer.emitters if emitter.watch == watch
        )
        self._owners.setdefault(watch, set()).add(handler)
        return handler

    def _retire_dead(self, watch: ObservedWatch) -> None:
        owners = self._owners.get(watch)
        if owners and not self.is_alive(next(iter(owners))):
            # Otherwise watchdog reuses the dead emitter for every new owner.
            self._observer.unschedule(watch)
            for handler in self._owners.pop(watch):
                del self._handles[handler]

    def unschedule(self, handle: object | None) -> None:
        """Remove the callback; tear down the emitter only for its last owner."""
        if not isinstance(handle, WatchdogHandler) or handle not in self._handles:
            return
        watch = self._handles[handle].watch
        owners = self._owners[watch]
        if len(owners) == 1:
            self._observer.unschedule(watch)
            del self._owners[watch]
        else:
            self._observer.remove_handler_for_watch(handle, watch)
            owners.remove(handle)
        del self._handles[handle]

    def is_alive(self, handle: object | None) -> bool:
        """Check the exact emitter that accepted this callback."""
        emitter = self._handles.get(handle)
        if emitter is None or not emitter.is_alive():
            return False
        # Watchdog 6's Linux emitter waits on a separate InotifyBuffer thread.
        # On unmount that reader can exit without waking the emitter. Other
        # platforms have no _inotify attribute and need only the emitter check.
        reader = getattr(emitter, "_inotify", emitter)
        return isinstance(reader, Thread) and reader.is_alive()
