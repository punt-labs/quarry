"""Find the enabled watch roots within a directory registration."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Self, final

from quarry.activation_reason import Reason
from quarry.daemon.scan_sweep import ScanSweep
from quarry.enablement_state import Activation
from quarry.sync_discovery import FileDiscovery

if TYPE_CHECKING:
    from collections.abc import Callable

    from quarry.daemon.fs_events import FsEvent, FsEventSource


@dataclass(frozen=True, slots=True)
class WatchRoots:
    """Keep the registration's document namespace separate from its watches."""

    directory: Path
    trees: tuple[Path, ...]
    automatic: bool

    @classmethod
    def plan(cls, root: Path, *, automatic: bool) -> WatchRoots | None:
        """Admit enabled islands even when their registered parent is disabled."""
        state = Activation.governing(root)
        if not state.dormant_checkout:
            return cls(root, (root,), automatic)
        if automatic and state.reason is Reason.PERSONAL_UNAVAILABLE:
            # Rechecking home access should not recursively walk the checkout.
            return None
        children = cls._enabled_descendants(root)
        if children:
            return cls(root, children, automatic)
        return None if automatic else cls(root, (), automatic=False)

    @staticmethod
    def _enabled_descendants(root: Path) -> tuple[Path, ...]:
        discovery = FileDiscovery(root)
        enabled: list[Path] = []
        for directory, names, _ in os.walk(root):
            path = Path(directory)
            if path != root and Activation.governing(path).enabled:
                enabled.append(path)
                names.clear()
            else:
                names[:] = sorted(
                    name for name in names if discovery.is_watchable_dir(path / name)
                )
        return tuple(enabled)

    def still_watchable(self) -> bool:
        """Drop queued deltas once all of this registration's watches go dormant."""
        return any(map(Activation.permits_watch, self.trees))

    def authorized(self) -> bool:
        """Check every planned tree again after asynchronous discovery."""
        if self.trees == (self.directory,):
            return Activation.permits_watch(self.directory)
        return all(Activation.governing(tree).enabled for tree in self.trees)

    def scan_request(self) -> ScanSweep.Request:
        """Keep document names relative to the registration, not a watched tree."""
        return ScanSweep.Request(self.directory, self.automatic)


@final
class ScheduledWatch:
    """The observer handles backing one registration's watch roots."""

    __slots__ = ("_handles", "_on_event", "_roots")

    _roots: WatchRoots
    _handles: list[object | None]
    _on_event: Callable[[FsEvent], None]

    def __new__(cls, roots: WatchRoots, on_event: Callable[[FsEvent], None]) -> Self:
        """Own the handles for one registration."""
        self = super().__new__(cls)
        self._roots = roots
        self._handles = []
        self._on_event = on_event
        return self

    @property
    def roots(self) -> WatchRoots:
        """Return the trees this watch represents."""
        return self._roots

    @classmethod
    def schedule(
        cls,
        source: FsEventSource,
        roots: WatchRoots,
        on_event: Callable[[FsEvent], None],
    ) -> ScheduledWatch:
        """Schedule each disjoint tree and retain its observer handle."""
        watch = cls(roots, on_event)
        watch._handles = [source.schedule(tree, on_event) for tree in roots.trees]
        return watch

    def repair(self, source: FsEventSource) -> bool:
        """Report any newly live tree; siblings can still need further retries."""
        restored = False
        for index, tree in enumerate(self._roots.trees):
            handle = self._handles[index]
            if not source.is_alive(handle):
                source.unschedule(handle)
                replacement = source.schedule(tree, self._on_event)
                self._handles[index] = replacement
                restored = source.is_alive(replacement) or restored
        return restored

    def unschedule(self, source: FsEventSource) -> None:
        """Release the registration's observer handles."""
        for handle in self._handles:
            source.unschedule(handle)

    def alive(self, source: FsEventSource) -> bool:
        """Report whether every tree is observed rather than scan-only."""
        return all(map(source.is_alive, self._handles))
