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

        A symlink that cannot be followed (to nothing, in a loop, through a
        directory that cannot be searched) is a marker, not an absence: git
        skips it and would answer for a repository further up, which says
        nothing about this one. The entry is looked at with ``lstat``, since
        ``Path.exists`` reports such a link as missing. Anything that cannot be
        examined is a marker too, and nothing here raises.
        """
        if not self.is_present():
            return False
        try:
            mode = self._path.stat().st_mode
            if stat.S_ISDIR(mode):
                return any(self._path.iterdir())
            return stat.S_ISREG(mode)
        except OSError:
            return True  # a dead link, or a directory that cannot be listed

    def is_accepted_by_git(self) -> bool:
        """Report whether git itself would take this entry as a repository.

        Stricter than :meth:`is_repository`, which errs toward refusing a
        write. This is for readers that must agree with git: a directory needs
        a ``HEAD``, and a file needs a ``gitdir:`` line naming a directory.
        Anything else makes git say "not a git repository".
        """
        try:
            mode = self._path.stat().st_mode
            if stat.S_ISDIR(mode):
                return (self._path / "HEAD").is_file()
            return stat.S_ISREG(mode) and self._gitfile_target().is_dir()
        except (OSError, ValueError):
            return False

    def _gitfile_target(self) -> Path:
        """Return the directory a ``.git`` file's ``gitdir:`` line names."""
        first = self._path.read_text(encoding="utf-8").partition("\n")[0]
        prefix, _, target = first.partition(":")
        if prefix != "gitdir" or not target.strip():
            msg = f"no gitdir line in {self._path}"
            raise ValueError(msg)
        return self.directory / target.strip()

    def is_present(self) -> bool:
        """Report whether the entry exists, a link that leads nowhere included."""
        try:
            self._path.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            return True  # present but undecidable: fail closed
        return True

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
