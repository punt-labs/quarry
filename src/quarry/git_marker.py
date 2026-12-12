"""Decide which ``.git`` entry makes a directory a repository, and walk to it."""

from __future__ import annotations

import stat
from typing import TYPE_CHECKING, Self, final

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@final
class GitMarker:
    """The ``.git`` entry of one directory, and whether it marks a checkout root.

    Every place that asks "is this the top of a checkout?" asks here, so the
    activation walk, the ethos sidecar walk, the scratch guard and the capture
    ignore check cannot disagree about where a checkout is.
    """

    __slots__ = ("_path",)

    _path: Path

    def __new__(cls, directory: Path) -> Self:
        """Name the ``.git`` entry *directory* would hold; it need not exist."""
        self = super().__new__(cls)
        self._path = directory / ".git"
        return self

    @property
    def path(self) -> Path:
        """Return the ``.git`` path, whether or not it exists."""
        return self._path

    @property
    def directory(self) -> Path:
        """Return the directory this marker would make a checkout root."""
        return self._path.parent

    def is_repository(self) -> bool:
        """Recognize a worktree pointer file or a ``.git`` directory with contents.

        A FIFO, socket or device holds nothing that could track a file, and git
        itself does not take one as a repository. A regular file counts even
        when git cannot parse it: git then refuses to operate there ("invalid
        gitfile format") instead of looking upward, so the write cannot be
        confirmed ignored. An empty ``.git`` directory holds nothing either, so
        it is not a stopping point: a checkout above it still owns the path.
        """
        if not self._path.exists():
            return False
        try:
            mode = self._path.stat().st_mode
            if stat.S_ISDIR(mode):
                return any(self._path.iterdir())
            return stat.S_ISREG(mode)
        except OSError:
            return True  # a directory that cannot be listed may hold an index

    @classmethod
    def nearest(cls, start: Path, *, include_parents: bool) -> Self | None:
        """Find the nearest repository marker at *start* or, if asked, above it."""
        candidates = (start, *start.parents) if include_parents else (start,)
        return next(
            (m for m in map(cls, candidates) if m.is_repository()),
            None,
        )

    @classmethod
    def checkout_roots(cls, start: Path) -> Iterator[Path]:
        """Yield *start* and its parents, ending with the first checkout root.

        Nothing above the checkout that contains *start* is yielded. With no
        checkout above *start*, the walk runs to the filesystem root.
        """
        for directory in (start, *start.parents):
            yield directory
            if cls(directory).is_repository():
                return
