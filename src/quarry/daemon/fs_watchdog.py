"""The :class:`FsEventSource` adapter over the ``watchdog`` library.

Everything else in the watch loop talks to the :class:`FsEventSource` Protocol
(:mod:`~quarry.daemon.fs_events`), so watchdog stays confined to this module
and its Linux collaborator :mod:`~quarry.daemon.inotify_prune_chain`.

One recursive watch per registered root (per-directory scheduling is wrong on
Linux: every ``ObservedWatch`` gets its own emitter, and each Linux emitter's
``Inotify`` wrapper calls the libc ``inotify_init()`` — one kernel INSTANCE plus
threads and fds per directory. ``fs.inotify.max_user_instances`` is a small
per-user limit, shared with IDEs/editors, so per-directory scheduling exhausts
it on a tree with only a modest number of directories).

``WatchdogSource`` instead picks the observer by platform (a module-scope
``platform.system()`` branch at the top of this file, so the import happens
once at process startup, not per-``WatchdogSource``): on Linux, an import
failure is loud (``logger.error``) and falls back rather than silently
reverting to unpruned recursive watching, so a future watchdog release that
renames the private internals :mod:`~quarry.daemon.inotify_prune`/
``inotify_prune_chain`` depend on is visible in the daemon's logs, not just
in a quietly-larger fd/watch footprint.

* **Linux** — :class:`~quarry.daemon.inotify_prune_chain.PrunedInotifyObserver`:
  one inotify instance per root (comfortably inside
  ``max_user_instances``), whose internal directory walk skips ignored
  directories per the shared :mod:`~quarry.sync_discovery` ignore spec — so
  the much larger ``max_user_watches`` budget (per-descriptor, with no
  per-user cap) is spent only on directories worth watching.
* **macOS and other platforms** — watchdog's standard recursive observer
  (FSEvents on macOS: one stream per root, no per-directory kernel cost at
  all, so nothing to prune at the schedule layer).
* **``use_polling=True``** (either platform) — the stat-walk
  ``PollingObserver``, an operator opt-out for large trees or where the
  native watcher is unavailable.

On the non-Linux and polling paths, ignore filtering happens where it always
has: the post-debounce submitter filter
(:class:`~quarry.daemon.watch_submit.WatchSubmitter`) applies the SAME
ignore spec before any event reaches the ingest queue.
"""

from __future__ import annotations

import logging
import platform
from functools import partial
from typing import TYPE_CHECKING, Self, final

from watchdog.observers import Observer
from watchdog.observers.polling import PollingObserver
from watchdog.utils import UnsupportedLibcError

from quarry.daemon.watch_subscriptions import WatchSubscriptions
from quarry.sync_discovery import FileDiscovery

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from watchdog.observers.api import BaseObserver

    from quarry.daemon.fs_events import FsEvent
    from quarry.daemon.inotify_prune_chain import (
        PrunedInotifyObserver as _PrunedInotifyObserverType,
    )

logger = logging.getLogger(__name__)

# Bound the observer-thread join at shutdown so a wedged native watcher can never
# hang the daemon's teardown.
_JOIN_TIMEOUT_S = 5.0

# The pruned Linux observer, or None off Linux -- imported at module scope
# (not lazily inside a function) so this is a plain conditional import, not a
# PLC0415 violation, and so pyright/mypy narrow the None-check below rather
# than needing a suppression.  Branches explicitly on platform.system(): a Linux
# host whose import fails (e.g. a future watchdog release
# renaming the private internals this module subclasses) is loud and
# distinct from the expected, silent macOS/Windows fallback -- an
# `except (ImportError, UnsupportedLibcError)` with no platform check would
# make "watchdog upgrade broke us" indistinguishable from "this is macOS",
# silently reverting a Linux host to UNPRUNED recursive watching with no
# signal at all.
_PrunedInotifyObserver: type[_PrunedInotifyObserverType] | None
if platform.system() == "Linux":
    try:
        from quarry.daemon.inotify_prune_chain import (
            PrunedInotifyObserver as _PrunedInotifyObserver,
        )
    except (ImportError, UnsupportedLibcError) as exc:
        logger.error(
            "watch: Linux pruned inotify observer unavailable (%s); "
            "falling back to UNPRUNED recursive watching",
            exc,
        )
        _PrunedInotifyObserver = None
else:
    _PrunedInotifyObserver = None


@final
class WatchdogSource:
    """One watchdog observer thread behind the :class:`FsEventSource` Protocol.

    ``use_polling`` selects the stat-walk ``PollingObserver`` — the zero-inotify,
    zero-FSEvents fallback an operator sets for large trees (or where the native
    watcher is unavailable).
    """

    __slots__ = ("_factory", "_observer", "_subscriptions")

    _factory: Callable[[], BaseObserver]
    _observer: BaseObserver
    _subscriptions: WatchSubscriptions

    def __new__(
        cls, *, use_polling: bool = False, poll_interval_s: float = 2.0
    ) -> Self:
        """Build and start a filesystem observer immediately.

        Args:
            use_polling: Use polling instead of the platform's native observer.
            poll_interval_s: Seconds between scans when polling is selected.

        Thread exhaustion leaves a degraded source until scheduling succeeds.
        """
        self = super().__new__(cls)
        self._factory = partial(
            cls._build_observer,
            use_polling=use_polling,
            poll_interval_s=poll_interval_s,
        )
        self._observer = self._factory()
        self._subscriptions = WatchSubscriptions(self._observer)
        try:
            self._observer.start()
        except (RuntimeError, OSError) as exc:
            logger.warning("watch: observer start failed (%s)", type(exc).__name__)
        return self

    def _ensure_observer(self) -> None:
        """Replace a dead dispatcher and discard its invalid handles together."""
        if not self._observer.is_alive():
            self.stop()
            self._observer = self._factory()
            self._subscriptions = WatchSubscriptions(self._observer)
            self._observer.start()

    @staticmethod
    def _build_observer(*, use_polling: bool, poll_interval_s: float) -> BaseObserver:
        """Return the platform-appropriate, not-yet-started observer.

        Picks the pruned Linux observer when the module-scope import at the
        top of this file succeeded (see ``_PrunedInotifyObserver``); falls
        back to watchdog's standard recursive observer everywhere else.
        Logs the choice at ``INFO`` so "which watcher am I
        running" is one grep-able line in the daemon's own log, rather than
        something only inferable from platform + the earlier import-failure
        ``logger.error`` (which fires only when the pruned path was tried
        and failed, not on every startup).
        """
        if use_polling:
            logger.info("watch: using PollingObserver (use_polling=True)")
            return PollingObserver(timeout=poll_interval_s)
        if _PrunedInotifyObserver is not None:
            logger.info("watch: using PrunedInotifyObserver (Linux, pruned)")
            return _PrunedInotifyObserver.create()
        logger.info("watch: using watchdog's standard recursive Observer")
        return Observer()

    def schedule(
        self, root: Path, on_event: Callable[[FsEvent], None]
    ) -> object | None:
        """Begin watching *root* recursively; ``None`` if the tree cannot be watched.

        Refuses up front (before touching the observer) when *root* is
        unresolvable or is a refused temp/scratch tree
        (:attr:`~quarry.sync_discovery.FileDiscovery.root_available`) — the
        same guard the bulk scan applies, so a stale scratch registration is
        never watched by any observer. Otherwise returns the watchdog
        subscription handle, or ``None`` when the OS refuses the watch
        (e.g. inotify instance/watch exhaustion) — the caller treats a
        ``None`` handle as "this tree is unwatched, rely on scans".

        Building a :class:`~quarry.sync_discovery.FileDiscovery` compiles
        the tree's ignore spec, which is written to never raise for a
        malformed ignore file
        (:meth:`~quarry.ignore_pattern.IgnoreFile.from_lines`); this is
        caught anyway because this method's whole
        contract is "never crash the caller, return ``None`` instead" — a
        second layer here is cheap and this is the one boundary a
        surprising ignore-spec failure would otherwise reach
        (:meth:`~quarry.daemon.watch_loop.WatchLoop.start` has no
        try/except around ``schedule``).
        """
        try:
            discovery = FileDiscovery(root)
        except Exception:
            logger.exception(
                "watch: cannot evaluate ignore rules for %s; relying on scans", root
            )
            return None
        if not discovery.root_available:
            logger.info("watch: refusing scratch/unresolvable root %s", root)
            return None
        try:
            self._ensure_observer()
            return self._subscriptions.schedule(root, on_event)
        except (OSError, RuntimeError) as exc:
            logger.warning("watch: cannot watch %s (%s); relying on scans", root, exc)
            return None

    def unschedule(self, handle: object | None) -> None:
        """Stop watching the tree associated with *handle* (a no-op if ``None``)."""
        if self._observer.is_alive():
            self._subscriptions.unschedule(handle)

    def is_alive(self, handle: object | None) -> bool:
        """Whether *handle*'s background emitter thread is still running.

        ``schedule()`` returning a handle only proves the watch was
        installed at that moment — it says nothing about later: an
        unhandled exception on the emitter's own thread (the ignore-spec paths
        here are hardened against that, but a future watchdog internals change
        is exactly the kind of surprise
        ``test_pins_the_watchdog_internals_this_module_subclasses`` exists
        to catch, not prevent) leaves the thread dead while the handle
        still looks "present" to every other check. Each scheduled tree
        shares an ``EventEmitter`` thread with other owners of that tree;
        ``BaseObserver.emitters``
        (public) plus ``EventEmitter.watch`` (public) find the one for
        *handle* at schedule time without reaching into ``BaseObserver``'s private
        ``_emitter_for_watch`` map.

        Thread-confinement invariant the schedule-time iteration depends on:
        ``BaseObserver.emitters`` returns the live ``self._emitters`` set
        with NO lock -- ``schedule()``/``unschedule()`` are the only
        mutators and both take ``BaseObserver._lock`` around their
        mutation. The roster schedules and unschedules on the event loop
        until shutdown, when the recovery task is retired before teardown.
        Keep observation and mutation on that same thread; moving scheduling
        to the threadpool would require locking to avoid concurrent iteration.
        """
        return self._observer.is_alive() and self._subscriptions.is_alive(handle)

    def stop(self) -> None:
        """Stop the observer and join its thread under a bounded timeout."""
        if self._observer.ident is None:
            return
        self._observer.stop()
        self._observer.join(timeout=_JOIN_TIMEOUT_S)
        if self._observer.is_alive():
            logger.warning(
                "watch: the observer thread did not stop within %.1fs; "
                "it may still be running",
                _JOIN_TIMEOUT_S,
            )
