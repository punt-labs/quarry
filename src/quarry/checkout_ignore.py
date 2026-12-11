"""Verify that Git excludes paths from a checkout's index."""

from __future__ import annotations

import errno
import os
import secrets
import shutil
import subprocess
from typing import TYPE_CHECKING, final

if TYPE_CHECKING:
    from pathlib import Path


@final
class CheckoutIgnore:
    """Use Git's own ignore rules without treating tracked files as ignored."""

    __slots__ = ()

    @classmethod
    def project_root(cls, directory: Path) -> Path:
        """Find the nearest Quarry project within the owning checkout."""
        directory = directory.resolve()
        marker = cls._find_marker(directory, include_parents=True)
        if marker is None or not cls._is_repository(marker):
            return directory
        root = marker.parent
        while directory != root:
            quarry = directory / ".punt-labs" / "quarry"
            if (quarry / "config.md").is_file() or (quarry / "enabled").is_file():
                return directory
            directory = directory.parent
        return root

    @classmethod
    def covers(
        cls,
        root: Path,
        paths: tuple[str, ...],
        *,
        include_parents: bool,
        private: tuple[str, ...] = (),
    ) -> bool | None:
        """Check the target checkout, or its enclosing checkout for a capture write.

        For enablement, an unrelated parent checkout's ignore must not prevent
        writing a rule to a project that can later become its own checkout, and
        only the root .gitignore can supply the project's persistent rule.
        Capture writes instead need protection in whichever checkout owns them.
        A tracked path among *paths* or *private* is never covered: ignore rules
        do not apply to it, so whatever is written there reaches the next commit.
        """
        marker = cls._find_marker(root, include_parents=include_parents)
        if marker is None:
            return None
        git = shutil.which("git")
        if git is None:
            return False
        owned = cls._owned_by_git(git, root, marker)
        if owned is not True:
            return owned
        if cls._tracks(git, root, (*paths, *private)):
            return False
        return cls._ignores(git, root, paths, include_parents=include_parents)

    @classmethod
    def _ignores(
        cls, git: str, root: Path, paths: tuple[str, ...], *, include_parents: bool
    ) -> bool:
        """Ask git whether its ignore rules (root rules only, if not parents) cover."""
        targets = os.fsencode("\0".join((*paths, "")))
        flags = () if include_parents else ("-v",)
        result = cls._git(git, root, ("check-ignore", "-z", *flags, "--stdin"), targets)
        if result.returncode != 0:
            return False
        if include_parents:
            return result.stdout == targets
        return cls._from_root_rules(result.stdout, paths)

    @classmethod
    def _owned_by_git(cls, git: str, root: Path, marker: Path) -> bool | None:
        """Return True when git opens the checkout *marker* names, None outside git.

        A ``.git`` that is a pointer file or holds ``HEAD`` is a repository even
        when git will not open it (another owner, corruption, a broken
        pointer); its rules are unknown, so it is refused (False), never
        treated as outside git, and never answered by a repository further up.
        Any other ``.git`` entry (an empty directory) is not a repository: the
        project is outside git unless git finds an enclosing checkout.
        """
        toplevel = cls._git(git, root, ("rev-parse", "--show-toplevel"))
        if not cls._is_repository(marker):
            return None if toplevel.returncode != 0 else True
        if toplevel.returncode != 0:
            return False
        return marker.parent.samefile(os.fsdecode(toplevel.stdout.rstrip(b"\n")))

    @classmethod
    def _tracks(cls, git: str, root: Path, paths: tuple[str, ...]) -> bool:
        """Report whether the index holds any of *paths*, or cannot be read."""
        result = cls._git(git, root, ("ls-files", "-z", "--", *paths))
        return result.returncode != 0 or result.stdout != b""

    @staticmethod
    def _git(
        git: str, root: Path, args: tuple[str, ...], stdin: bytes = b""
    ) -> subprocess.CompletedProcess[bytes]:
        """Run one git command in *root*; the caller reads its exit status.

        Every ``GIT_*`` variable is dropped: the writer's ``GIT_DIR``,
        ``GIT_WORK_TREE`` or config overrides would make git answer for some
        other repository, or with rules the checkout's owner does not have.
        """
        environ = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        return subprocess.run(  # noqa: S603
            [git, *args],
            cwd=root,
            env=environ,
            capture_output=True,
            check=False,
            input=stdin,
            timeout=5,
        )

    @staticmethod
    def _from_root_rules(output: bytes, paths: tuple[str, ...]) -> bool:
        """Match each verbose result against a positive root .gitignore rule."""
        fields = output.split(b"\0")[:-1]
        matches = zip(fields[::4], fields[2::4], fields[3::4], strict=True)
        return tuple(
            path
            for source, pattern, path in matches
            if source == b".gitignore" and not pattern.startswith(b"!")
        ) == tuple(map(os.fsencode, paths))

    @classmethod
    def protect_future_checkout(cls, directory: int, child: str) -> None:
        """Exclude the captures directory before Git is initialized above it."""
        rules = os.fsencode(f"/{child}/\n/.gitignore\n")
        try:
            cls._verify_marker(directory, rules)
        except FileNotFoundError:
            cls._publish_marker(directory, rules)

    @classmethod
    def _publish_marker(cls, directory: int, rules: bytes) -> None:
        """Publish a completed marker without replacing an existing rule file."""
        temp = f".gitignore.quarry-{secrets.token_hex(8)}"
        fd = os.open(
            temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory
        )
        try:
            cls._sync_marker(fd, rules)
            try:
                os.link(temp, ".gitignore", src_dir_fd=directory, dst_dir_fd=directory)
            except FileExistsError:
                cls._verify_marker(directory, rules)
        finally:
            os.unlink(temp, dir_fd=directory)

    @staticmethod
    def _sync_marker(fd: int, rules: bytes) -> None:
        """Write the complete small rule file or close it and fail."""
        try:
            if os.write(fd, rules) != len(rules):
                msg = "incomplete write of capture ignore marker"
                raise OSError(errno.EIO, msg)
            os.fsync(fd)
        finally:
            os.close(fd)

    @classmethod
    def _verify_marker(cls, directory: int, rules: bytes) -> None:
        """Do not follow or replace an existing ignore file."""
        fd = os.open(
            ".gitignore", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
        try:
            if os.read(fd, len(rules) + 1) != rules:
                msg = "cannot verify the captures directory's .gitignore"
                raise PermissionError(msg)
        finally:
            os.close(fd)

    @staticmethod
    def _is_repository(marker: Path) -> bool:
        """Recognize a worktree pointer file or a directory holding ``HEAD``."""
        return marker.is_file() or (marker / "HEAD").is_file()

    @staticmethod
    def _find_marker(root: Path, *, include_parents: bool) -> Path | None:
        """Recognize both Git directories and worktree pointer files."""
        candidates = (root, *root.parents) if include_parents else (root,)
        markers = (path / ".git" for path in candidates)
        return next((marker for marker in markers if marker.exists()), None)
