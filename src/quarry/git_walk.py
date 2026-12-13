"""The directories git examines, nearest first, when it looks for a repository."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Final, Self, final

if TYPE_CHECKING:
    from collections.abc import Iterator

_CEILINGS: Final = "GIT_CEILING_DIRECTORIES"
_ACROSS: Final = "GIT_DISCOVERY_ACROSS_FILESYSTEM"
_TRUE_WORDS: Final = frozenset({"true", "yes", "on"})
_FALSE_WORDS: Final = frozenset({"false", "no", "off", ""})
_SEP: Final = os.sep


@final
class GitWalk:
    """The upward walk of git's ``setup_git_directory``, as ethos ports it.

    Mirrors ``gitenv.WalkEnv`` in ethos (``internal/gitenv/walk.go``). The
    starting directory is always examined. A ``GIT_CEILING_DIRECTORIES`` entry
    stops the walk only when it is a proper ancestor, and then neither it nor
    anything above it is examined. A parent on another filesystem also stops
    the walk unless ``GIT_DISCOVERY_ACROSS_FILESYSTEM`` is a true boolean.
    """

    __slots__ = ("_start",)

    _start: Path

    def __new__(cls, start: Path) -> Self:
        """Resolve *start* to its physical path, as git's ``getcwd`` does."""
        self = super().__new__(cls)
        self._start = start.resolve()
        return self

    def directories(self) -> Iterator[Path]:
        """Yield the start, then each parent git would examine (``WalkEnv``)."""
        start = self._start
        offset = self._ceiling_offset(str(start), self._ceilings())
        device = self._device(start)
        one_filesystem = device is not None and not self._across_filesystems()
        yield start
        current = start
        while (parent := current.parent) != current:
            if self._cut(parent) <= offset:
                return
            if one_filesystem and self._device(parent) != device:
                return
            yield parent
            current = parent

    @staticmethod
    def _cut(parent: Path) -> int:
        """Return where git cuts the path at the separator that ends *parent*."""
        return 0 if str(parent) == _SEP else len(str(parent))

    @staticmethod
    def _device(path: Path) -> int | None:
        """Return the device of *path*, or ``None`` when it cannot be read."""
        try:
            return path.stat().st_dev
        except OSError:
            return None

    @staticmethod
    def _across_filesystems() -> bool:
        """Mirror ``acrossFilesystems``: unset or not a boolean is false."""
        word = os.environ.get(_ACROSS)
        if word is None:
            return False
        lowered = word.lower()
        if lowered in _TRUE_WORDS:
            return True
        if lowered in _FALSE_WORDS:
            return False
        try:
            return int(word) != 0
        except ValueError:
            return False

    @staticmethod
    def _ceilings() -> list[str]:
        """Mirror ``gitCeilings`` (git's ``canonicalize_ceiling_entry``).

        A relative entry is ignored. An entry before any empty entry is
        resolved to its real path and ignored when that fails. An entry after
        an empty entry is kept exactly as written.
        """
        ceilings: list[str] = []
        as_written = False
        for entry in os.environ.get(_CEILINGS, "").split(os.pathsep):
            if not entry:
                as_written = True
            elif not Path(entry).is_absolute():
                continue
            elif as_written:
                ceilings.append(entry)
            else:
                try:
                    ceilings.append(str(Path(entry).resolve(strict=True)))
                except (OSError, RuntimeError):
                    continue
        return ceilings

    @staticmethod
    def _ceiling_offset(path: str, ceilings: list[str]) -> int:
        """Mirror ``ceilingOffset`` (git's ``longest_ancestor_length``).

        Return the length of the longest ceiling that is a proper ancestor of
        *path*, or -1 when none is. The comparison is on the strings.
        """
        if path == _SEP:
            return -1
        longest = -1
        for ceiling in ceilings:
            n = len(ceiling) - 1 if ceiling.endswith(_SEP) else len(ceiling)
            if path.startswith(ceiling[:n]) and len(path) > n + 1 and path[n] == _SEP:
                longest = max(longest, n)
        return longest
