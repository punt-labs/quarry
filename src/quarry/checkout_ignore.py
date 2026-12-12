"""Verify that Git excludes paths from a checkout's index."""

from __future__ import annotations

import errno
import os
import secrets
import shutil
import stat
import subprocess
from typing import TYPE_CHECKING, final

from quarry.capture_refusals import CaptureIgnoreCheckError

if TYPE_CHECKING:
    from pathlib import Path


@final
class CheckoutIgnore:
    """Use Git's own ignore rules without treating tracked files as ignored.

    A checkout is recognized by a ``.git`` entry at or above the project. A bare
    repository used with a separate work tree and no ``.git`` entry (dotfiles
    style, ``git --git-dir=~/.dotfiles --work-tree=~``) is not covered: nothing
    at or above the project names it, and the ``GIT_*`` variables that would are
    stripped.
    """

    __slots__ = ()

    @classmethod
    def project_root(cls, directory: Path) -> Path:
        """Find the nearest Quarry project within the owning checkout."""
        directory = directory.resolve()
        marker = cls._find_marker(directory, include_parents=True)
        if marker is None:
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
        raising: bool = False,
    ) -> bool | None:
        """Check the target checkout, or its enclosing checkout for a capture write.

        For enablement, an unrelated parent checkout's ignore must not prevent
        writing a rule to a project that can later become its own checkout, and
        only the root .gitignore can supply the project's persistent rule.
        Capture writes instead need protection in whichever checkout owns them.
        A tracked path among *paths* or *private* is never covered: ignore rules
        do not apply to it, so whatever is written there reaches the next commit.
        A check git could not answer (a missing git, a checkout git will not
        open, an unreadable index) counts as not covered, unless *raising*:
        then it raises :class:`CaptureIgnoreCheckError`, so a caller can refuse
        without telling the user a rule is missing.
        """
        try:
            return cls._verdict(
                root, paths, include_parents=include_parents, private=private
            )
        except CaptureIgnoreCheckError:
            if raising:
                raise
            return False

    @classmethod
    def _verdict(
        cls,
        root: Path,
        paths: tuple[str, ...],
        *,
        include_parents: bool,
        private: tuple[str, ...],
    ) -> bool | None:
        """Ask git; None means the project is outside git."""
        marker = cls._find_marker(root, include_parents=include_parents)
        if marker is None:
            return None
        git = shutil.which("git")
        if git is None:
            raise CaptureIgnoreCheckError(errno.ENOENT, "git is not on PATH")
        cls._require_git_answers_for(git, root, marker)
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
        args = ("check-ignore", "-z", *flags, "--stdin")
        result = cls._git(git, root, args, targets)
        if result.returncode == 1:  # git's "none of these is ignored"
            return False
        if result.returncode != 0:
            raise CaptureIgnoreCheckError.from_git(args, result)
        if include_parents:
            return result.stdout == targets
        return cls._from_root_rules(result.stdout, paths)

    @classmethod
    def _require_git_answers_for(cls, git: str, root: Path, marker: Path) -> None:
        """Raise unless git opens the checkout *marker* names.

        *marker* is a repository: a pointer file or a directory holding anything
        at all. Such a ``.git`` is one even when git will not open it (another
        owner, corruption, a lost ``HEAD``, a broken pointer): what it still
        holds, an index above all, may track the capture path, and its rules are
        unknown. Git's failure is raised, never treated as outside git, and
        never answered by a repository further up.
        """
        args = ("rev-parse", "--show-toplevel")
        toplevel = cls._git(git, root, args)
        if toplevel.returncode != 0:
            raise CaptureIgnoreCheckError.from_git(args, toplevel)
        if not marker.parent.samefile(os.fsdecode(toplevel.stdout.rstrip(b"\n"))):
            # git skipped the project's own .git and answered for a checkout
            # above it, whose ignore rules say nothing about this one
            msg = "git answered for a different checkout than the project's .git"
            raise CaptureIgnoreCheckError(errno.EIO, msg)

    @classmethod
    def _tracks(cls, git: str, root: Path, paths: tuple[str, ...]) -> bool:
        """Report whether the index holds any of *paths*; raise if it cannot be read."""
        args = ("ls-files", "-z", "--", *paths)
        result = cls._git(git, root, args)
        if result.returncode != 0:
            raise CaptureIgnoreCheckError.from_git(args, result)
        return result.stdout != b""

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
        """Recognize a worktree pointer file or a ``.git`` directory with contents.

        A FIFO, socket or device holds nothing that could track a file, and git
        itself does not take one as a repository. A regular file counts even
        when git cannot parse it: git then refuses to operate there ("invalid
        gitfile format") instead of looking upward, so the write cannot be
        confirmed ignored.
        """
        try:
            mode = marker.stat().st_mode
            if stat.S_ISDIR(mode):
                return any(marker.iterdir())
            return stat.S_ISREG(mode)
        except OSError:
            return True  # a directory that cannot be listed may hold an index

    @classmethod
    def _find_marker(cls, root: Path, *, include_parents: bool) -> Path | None:
        """Find the nearest ``.git`` that is a repository, skipping empty ones.

        An empty ``.git`` directory holds nothing that could track a file, so it
        is not a stopping point: a checkout above it still owns the path.
        """
        candidates = (root, *root.parents) if include_parents else (root,)
        markers = (path / ".git" for path in candidates)
        return next((m for m in markers if m.exists() and cls._is_repository(m)), None)
