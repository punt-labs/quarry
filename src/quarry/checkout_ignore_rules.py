"""Select the shared ignore rules Quarry needs in a checkout."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self, final

from quarry.capture_directory import CaptureDirectory
from quarry.file_lock import FILE_LOCK_GITIGNORE_GLOB

if TYPE_CHECKING:
    from pathlib import Path

CAPTURES_GITIGNORE_ENTRY = CaptureDirectory.IGNORE

_ENTRIES = (
    CAPTURES_GITIGNORE_ENTRY,
    FILE_LOCK_GITIGNORE_GLOB,
    ".punt-labs/**/*.local.*",
    ".punt-labs/local/",
    "CLAUDE.local.md",
    ".claude/settings.local.json",
)


@final
class CheckoutIgnoreRules:
    """Cover captures, lock artifacts, and personal-scope paths."""

    __slots__ = ("_root",)

    _root: Path

    def __new__(cls, root: Path) -> Self:
        """Bind the required exclusions to this checkout's state."""
        self = super().__new__(cls)
        self._root = root
        return self

    def missing_from(self, content: str) -> tuple[str, ...]:
        """Return only absent rules, including a legacy capture path if present."""
        present = set(content.splitlines())
        if CaptureDirectory(self._root).is_ignored("session-probe.md"):
            present.add(CAPTURES_GITIGNORE_ENTRY)
        entries: tuple[str, ...] = _ENTRIES
        if (self._root / CaptureDirectory.LEGACY).exists(follow_symlinks=False):
            entries = (*entries, f"{CaptureDirectory.LEGACY}/")
        return tuple(entry for entry in entries if entry not in present)
