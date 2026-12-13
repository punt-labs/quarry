"""Decide which ``.git`` entry makes a directory a repository, and walk to it."""

from __future__ import annotations

import errno
import stat
from contextlib import suppress
from typing import TYPE_CHECKING, Final, Self, final

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


# Looking at a ``.git`` that is absent, or a link that loops, is what git skips.
_SKIPPED_ERRNOS: Final = frozenset({errno.ENOENT, errno.ELOOP})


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
        """Report whether git itself takes this entry as a repository.

        Mirrors ethos's ``examineGit`` and ``usableGitDir``
        (``internal/resolve/resolve.go``, ``internal/gitenv/gitenv.go``). A
        directory needs a ``HEAD`` (a regular file, or a symlink into
        ``refs/``) and ``objects/`` and ``refs/`` directories in its common
        directory. A gitfile must name such a directory.

        ``False`` means git skips the entry and looks in the parent: nothing
        there, a link that leads nowhere, a FIFO, a directory that is not a
        repository. Where git itself stops with an error instead of skipping
        (a gitfile that is malformed or names no repository, an entry that
        cannot be read), this raises ``OSError`` or ``ValueError``.
        """
        mode = self._stat_mode()
        if mode is None:
            return False
        if stat.S_ISDIR(mode):
            return self._usable_git_dir(self._path)
        return stat.S_ISREG(mode) and self._gitfile_is_usable()

    def git_directory(self) -> Path:
        """Return the git directory this entry is, or the one its gitfile names.

        Raises ``OSError`` or ``ValueError`` for a gitfile that cannot be read
        or does not name a directory, like :meth:`is_accepted_by_git`.
        """
        return self._gitfile_target() if self._path.is_file() else self._path

    def _stat_mode(self) -> int | None:
        """Return the mode of the entry git would open, or ``None`` if git skips it.

        Nothing there and a link that loops or leads nowhere are skipped; any
        other failure to look at the entry is an error git stops on.
        """
        try:
            return self._path.stat().st_mode
        except OSError as exc:
            if exc.errno in _SKIPPED_ERRNOS:
                return None
            raise

    def _gitfile_is_usable(self) -> bool:
        """Return ``True`` when the gitfile names a git directory, else raise."""
        target = self._gitfile_target()
        if not self._usable_git_dir(target):
            msg = f"{self._path} names {target}, which is not a git directory"
            raise ValueError(msg)
        return True

    def _gitfile_target(self) -> Path:
        """Return the directory a gitfile names (``examineGit``).

        The file is ``gitdir: `` at offset 0 and then a path; only trailing
        CR and LF are stripped. A relative path is relative to the gitfile.
        """
        text = self._path.read_text(encoding="utf-8").rstrip("\r\n")
        target = text.removeprefix("gitdir: ")
        if target == text or not target:
            msg = f"no gitdir line in {self._path}"
            raise ValueError(msg)
        return self.directory / target

    @classmethod
    def _usable_git_dir(cls, dot: Path) -> bool:
        """Mirror ``usableGitDir``: HEAD, then ``objects/`` and ``refs/``."""
        if not cls._head_is_usable(dot):
            return False
        common = cls._common_dir(dot)
        return cls._is_searchable_dir(common / "objects") and cls._is_searchable_dir(
            common / "refs"
        )

    @classmethod
    def _head_is_usable(cls, dot: Path) -> bool:
        """Accept a regular ``HEAD`` or a symlink into ``refs/``, dangling or not."""
        head = dot / "HEAD"
        if head.is_symlink():
            return str(head.readlink()).startswith("refs/")
        if not cls._is_regular_file(head):
            return False
        with head.open("rb"):
            return True

    @staticmethod
    def _is_regular_file(path: Path) -> bool:
        """Report whether *path* is a regular file, without opening anything."""
        try:
            return stat.S_ISREG(path.stat().st_mode)
        except FileNotFoundError:
            return False

    @staticmethod
    def _read_pointer(pointer: Path) -> str:
        """Return the text of a regular file, or ``""`` for anything else."""
        return pointer.read_text(encoding="utf-8").strip() if pointer.is_file() else ""

    @classmethod
    def _common_dir(cls, dot: Path) -> Path:
        """Return the directory holding ``objects/`` and ``refs/`` for *dot*.

        A linked worktree's git directory names it in ``commondir``.
        """
        pointer = dot / "commondir"
        if not pointer.exists():
            return dot
        text = cls._read_pointer(pointer)
        common = dot / text
        if not (text and common.is_dir()):
            msg = f"{pointer} does not name a directory"
            raise ValueError(msg)
        return common

    @staticmethod
    def _is_searchable_dir(path: Path) -> bool:
        """Report whether *path* is a directory that can be searched."""
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            return False
        if not stat.S_ISDIR(mode):
            return False
        with suppress(FileNotFoundError):
            (path / ".quarry-access-probe").lstat()
        return True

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
