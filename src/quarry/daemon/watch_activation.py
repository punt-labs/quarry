"""Apply checkout activation to file paths in automatic indexing."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self, final

from quarry.enablement_state import Activation
from quarry.sync_discovery import FileDiscovery

if TYPE_CHECKING:
    from pathlib import Path


@final
class WatchActivation:
    """Cache effective directory policy for one batch or bulk scan."""

    __slots__ = ("_permitted", "_require_enabled")

    _permitted: dict[Path, bool]
    _require_enabled: bool

    def __new__(cls, root: Path) -> Self:
        """Start with no cached directory decisions."""
        self = super().__new__(cls)
        self._permitted = {}
        self._require_enabled = not Activation.permits_watch(root)
        return self

    def permits(self, path: Path) -> bool:
        """Apply both enclosing and target policy to a symlinked file."""
        if not self._permits_directory(path.parent):
            return False
        if not path.is_symlink():
            return True
        try:
            target = path.resolve()
        except (OSError, RuntimeError, ValueError):
            return False
        return self._permits_directory(target.parent)

    def _permits_directory(self, directory: Path) -> bool:
        if directory not in self._permitted:
            state = Activation.governing(directory)
            self._permitted[directory] = (
                state.enabled if self._require_enabled else not state.dormant_checkout
            )
        return self._permitted[directory]


@final
class WatchFileDiscovery:
    """Combine live discovery rules with effective checkout activation."""

    __slots__ = ("_activation", "_discovery")

    _activation: WatchActivation
    _discovery: FileDiscovery

    def __new__(cls, root: Path) -> Self:
        """Bind event filtering to the registered root."""
        self = super().__new__(cls)
        self._activation = WatchActivation(root)
        self._discovery = FileDiscovery(root)
        return self

    def is_indexable(self, path: Path, extensions: frozenset[str]) -> bool:
        """Check whether an automatic index job is allowed."""
        return self._discovery.is_indexable(
            path, extensions
        ) and self._activation.permits(path)

    def is_deletable(self, path: Path, extensions: frozenset[str]) -> bool:
        """Check whether an automatic delete job is allowed."""
        return self._discovery.is_deletable(
            path, extensions
        ) and self._activation.permits(path)
