"""A project's captures directory, opened without following a symlink at any level."""

from __future__ import annotations

import contextlib
import errno
import os
import stat
from typing import TYPE_CHECKING, ClassVar, Self, final

from quarry.checkout_ignore import CheckoutIgnore

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

_REFUSED = frozenset({errno.ELOOP, errno.ENOTDIR})


class CaptureSymlinkError(OSError):
    """A level of the captures path is a symlink, or not a directory."""


class CaptureUnignoredError(PermissionError):
    """The git checkout does not ignore the captures directory, so none is written.

    It stays a ``PermissionError`` with errno ``EACCES`` so code that handles
    ``OSError`` by errno still treats it as a refusal, while a caller that
    wants to tell the user the remedy can catch this class and not confuse it
    with a filesystem that denied the write.  *CAUSE* is the result's cause:
    constant, so a run report groups every such refusal under one line.
    """

    CAUSE: ClassVar[str] = "not ignored by git"


@final
class CaptureDirectory:
    """The captures directory under a project root, reached one level at a time.

    The project root itself may be reached through a symlink (a repository
    checked out through one is ordinary).  Every level below it is opened with
    ``O_NOFOLLOW`` relative to the level above, so a symlink at any of them is
    refused, and one planted after a check cannot be followed: there is no
    check, only the open.  The returned descriptor is the directory itself, so
    everything done through it stays inside it.
    """

    RELATIVE: ClassVar[tuple[str, ...]] = (".punt-labs", "local", "quarry", "captures")
    RELATIVE_PATH: ClassVar[str] = "/".join(RELATIVE)
    LEGACY: ClassVar[str] = ".punt-labs/quarry/captures"
    IGNORE: ClassVar[str] = RELATIVE_PATH + "/"
    IGNORE_PATTERNS: ClassVar[tuple[str, str]] = (IGNORE, LEGACY + "/")
    MARKER: ClassVar[str] = "/".join((*RELATIVE[:-1], ".gitignore"))

    __slots__ = ("_root",)

    _root: Path

    def __new__(cls, root: Path) -> Self:
        """Anchor capture-directory traversal at the supplied project root."""
        self = super().__new__(cls)
        self._root = root.resolve()
        return self

    @classmethod
    def path_at(cls, root: Path) -> Path:
        """Return the project's private captures path (PLD-2)."""
        return root.joinpath(*cls.RELATIVE)

    def is_ignored(self, name: str, *, include_parents: bool = False) -> bool | None:
        """Check the directory and target; return None when not in Git."""
        return CheckoutIgnore.covers(
            self._root,
            (self.IGNORE, f"{self.IGNORE}{name}"),
            include_parents=include_parents,
            private=(self.MARKER,),
        )

    @contextlib.contextmanager
    def opened_for_write(self, name: str) -> Generator[int]:
        """Open safely and refuse writes unless the checkout excludes this target.

        A symlink already in the path is refused first: git cannot look past
        one and answers as if the path were not ignored, which would send the
        user to .gitignore for a link they must remove.  The ignore refusal
        comes before any creating open: a missing directory must not be
        reported instead of the ignore rule the checkout lacks.  The marker is
        written or verified on every write, even where the checkout already
        ignores captures: that answer comes from the writer's own git
        configuration, which another user of the checkout lacks.
        """
        # The same no-follow walk a write makes, creating nothing.  It only
        # picks the report: a link is reported ahead of the ignore rule, and
        # anything else it meets (a missing or unreadable level) is left for
        # the creating open below, which reports real I/O errors and follows
        # no link planted after this walk either.
        try:
            os.close(self.open(create=False))
        except CaptureSymlinkError:
            raise
        except OSError:
            pass
        if self.is_ignored(name, include_parents=True) is False:
            msg = f"protect {self.IGNORE} in .gitignore, untracked"
            raise CaptureUnignoredError(errno.EACCES, msg)
        with self.opened(create=True, protect=True) as fd:
            yield fd

    @contextlib.contextmanager
    def opened(self, *, create: bool, protect: bool = False) -> Generator[int]:
        """Hold a descriptor for the directory for the length of the block."""
        fd = self.open(create=create, protect=protect)
        try:
            yield fd
        finally:
            os.close(fd)

    def open(self, *, create: bool, protect: bool = False) -> int:
        """Return a descriptor for the directory, creating it if *create*.

        The caller closes it.  The captures directory itself is created
        owner-only (0700); the levels above it, which hold other state, are 0755.

        Raises:
            CaptureSymlinkError: A level below the project root is a symlink, or
                not a directory.
            FileNotFoundError: A level is missing and *create* is false.
        """
        fd = os.open(self._root, os.O_RDONLY | os.O_DIRECTORY)
        *levels, leaf = self.RELATIVE
        for part in levels:
            fd = self._step(fd, part, 0o755, create=create)
        return self._step(fd, leaf, 0o700, create=create, protect=protect)

    @classmethod
    def _step(
        cls, parent: int, name: str, mode: int, *, create: bool, protect: bool = False
    ) -> int:
        """Descend from *parent* to *name*, closing *parent* however that ends.

        With *protect*, the ignore marker is published in *parent* before the
        descent, so no capture lands in a directory a later checkout could track.
        """
        try:
            if protect:
                CheckoutIgnore.protect_future_checkout(parent, name)
            return cls._descend(parent, name, mode, create=create)
        finally:
            os.close(parent)

    @classmethod
    def _descend(cls, parent: int, name: str, mode: int, *, create: bool) -> int:
        """Return a descriptor for *name* under *parent*, never through a symlink."""
        try:
            return cls._open_at(parent, name)
        except FileNotFoundError:
            if not create:
                raise
        with contextlib.suppress(FileExistsError):  # a writer beside us made it
            os.mkdir(name, mode, dir_fd=parent)
        return cls._open_at(parent, name)  # refused the same way, whoever made it

    @staticmethod
    def _open_at(parent: int, name: str) -> int:
        """Open the directory *name* under *parent* without following a symlink."""
        try:
            return os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
            )
        except OSError as exc:
            if exc.errno not in _REFUSED:
                raise
            what = CaptureDirectory._refused_entry(parent, name, exc.errno)
            raise CaptureSymlinkError(
                exc.errno, f"{name} is {what} in the path"
            ) from exc

    @staticmethod
    def _refused_entry(parent: int, name: str, code: int | None) -> str:
        """Name what stood at *name* when the no-follow directory open refused it.

        Linux answers that open of a symlink with ENOTDIR, the same errno as a
        regular file, so only the entry itself tells the two apart.  An entry
        gone by the time it is examined keeps the errno's own wording.
        """
        if code == errno.ELOOP:
            return "a symlink"
        try:
            mode = os.lstat(name, dir_fd=parent).st_mode
        except OSError:
            return "a non-directory"
        return "a symlink" if stat.S_ISLNK(mode) else "a non-directory"
