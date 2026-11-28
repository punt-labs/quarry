"""Read the disk and registry views for a sync plan."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Self, final

from quarry.sync_discovery import FileDiscovery

if TYPE_CHECKING:
    from collections.abc import Callable

    from quarry.sync_file_store import FileRecord
    from quarry.sync_registry import SyncRegistry


@final
class SyncSources:
    """Keep excluded paths out of both sides of reconciliation."""

    __slots__ = ("_discovery", "_extensions", "_registry")

    _discovery: FileDiscovery
    _extensions: frozenset[str]
    _registry: SyncRegistry

    def __new__(
        cls, directory: Path, extensions: frozenset[str], registry: SyncRegistry
    ) -> Self:
        """Bind file discovery and registry reads for the scan."""
        self = super().__new__(cls)
        self._discovery = FileDiscovery(directory)
        self._extensions = extensions
        self._registry = registry
        return self

    def registered_files(self, collection: str) -> list[FileRecord]:
        """Read all registry rows before applying scan policy."""
        return self._registry.files.list_files(collection)

    @property
    def discovery_reliable(self) -> bool:
        """Return whether the last disk scan can safely drive deletions."""
        return self._discovery.discovery_reliable

    def select(
        self, rows: list[FileRecord], permits: Callable[[Path], bool] | None
    ) -> tuple[list[Path], dict[str, FileRecord]]:
        """Return only discovered files and registry rows the scan can change."""
        disk = self._discovery.discover(self._extensions)
        if permits is None:
            return disk, {row.path: row for row in rows}
        return list(filter(permits, disk)), {
            row.path: row for row in rows if permits(Path(row.path))
        }
