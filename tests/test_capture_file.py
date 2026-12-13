"""CaptureFile: owner-only, never through a symlink at any level, durable."""

from __future__ import annotations

import errno
import fcntl
import logging
import os
import stat
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from quarry.artifacts import SessionArtifacts
from quarry.capture import CaptureRequest
from quarry.capture_directory import CaptureDirectory
from quarry.capture_file import CaptureFile
from quarry.capture_outcome import CaptureOutcome
from quarry.capture_refusals import CaptureIgnoreCheckError, CaptureUnignoredError
from quarry.capture_temp import CaptureTemp
from quarry.checkout_ignore import CheckoutIgnore
from quarry.git_marker import GitMarker
from quarry.gitignore import CAPTURES_GITIGNORE_ENTRY, QuarryGitignore

_NAME = "session-abcd1234.md"
_EMPTY_ARTIFACTS = SessionArtifacts(
    commit_shas=(), pr_numbers=(), branch_names=(), bead_ids=()
)


def test_git_capture_needs_the_private_zone_ignored(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)
    legacy = tmp_path / ".punt-labs" / "quarry" / "captures"
    legacy.mkdir(parents=True)
    (legacy / _NAME).write_text("legacy capture")
    gitignore = tmp_path / ".gitignore"
    gitignore.write_text(".punt-labs/quarry/captures/\n")

    new_path = tmp_path / ".punt-labs" / "local" / "quarry" / "captures" / _NAME
    assert _write(tmp_path) is CaptureOutcome.FAILED
    assert not new_path.parent.exists()

    gitignore.write_text(".punt-labs/quarry/captures/\n.punt-labs/**/local\n")
    assert _write(tmp_path) is CaptureOutcome.WRITTEN
    assert new_path.is_file()
    assert (legacy / _NAME).read_text() == "legacy capture"

    subprocess.run(
        ["git", "add", "-f", "--", str(new_path)],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    assert _write(tmp_path) is CaptureOutcome.FAILED


def test_a_checkout_that_does_not_ignore_captures_is_refused_not_missing(
    tmp_path: Path,
) -> None:
    """The refusal names the missing ignore rule; it is not a missing directory."""
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)

    result = CaptureFile(_request(tmp_path)).write()

    assert result.outcome is CaptureOutcome.FAILED
    assert result.cause == "not ignored by git"
    assert not _captures(tmp_path).exists()


def test_a_refused_checkout_warns_with_the_ignore_rule_and_no_path(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The warning tells the user what to add to .gitignore, never where they are."""
    _repository(tmp_path)

    with caplog.at_level(logging.WARNING, logger="quarry.capture_file"):
        CaptureFile(_request(tmp_path)).write()

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert ".punt-labs/local/" in message
    assert ".gitignore" in message
    assert "untracked" in message
    assert "pre-compact" in message  # which producer refused, as other failures say
    assert str(tmp_path) not in message
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_an_unreadable_level_still_gets_the_ignore_remedy(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Only a link is reported ahead of the ignore rule; a denied walk is not."""
    _repository(tmp_path)
    private = tmp_path / ".punt-labs" / "local"
    private.mkdir(parents=True)
    private.chmod(0)
    try:
        if os.access(private, os.X_OK):
            pytest.skip("a privileged user (root) is not denied by mode 000")
        with caplog.at_level(logging.WARNING, logger="quarry.capture_file"):
            result = CaptureFile(_request(tmp_path)).write()
    finally:
        private.chmod(0o755)

    assert (result.outcome, result.cause) == (
        CaptureOutcome.FAILED,
        "not ignored by git",
    )
    assert ".gitignore" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def _assert_ignore_check_failed(
    root: Path, caplog: pytest.LogCaptureFixture, reason: str
) -> None:
    """The write is refused with its own cause, naming git's failure, not a rule."""
    with caplog.at_level(logging.WARNING, logger="quarry.capture_file"):
        result = CaptureFile(_request(root)).write()

    assert (result.outcome, result.cause) == (
        CaptureOutcome.FAILED,
        "ignore check failed",
    )
    assert not _captures(root).exists()
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    message = warning.getMessage()
    assert reason in message
    assert ".gitignore" not in message
    assert str(root) not in message
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_git_missing_from_path_fails_closed_without_the_ignore_remedy(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No git means no answer about the ignore rule, not a missing rule."""
    _repository(tmp_path, ignore=".punt-labs/local/\n")
    empty = tmp_path.parent / f"{tmp_path.name}-no-git"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))

    _assert_ignore_check_failed(tmp_path, caplog, "git is not on PATH")


def test_a_corrupt_index_fails_closed_naming_gits_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Git exits 128 on a broken index; that is a failed check, not "not ignored"."""
    _repository(tmp_path, ignore=".punt-labs/local/\n")
    (tmp_path / ".git" / "index").write_bytes(b"not an index")

    _assert_ignore_check_failed(
        tmp_path,
        caplog,
        "git ls-files exited 128: fatal: .git/index: index file smaller than expected",
    )


def test_gits_failure_names_its_first_line_without_absolute_paths() -> None:
    """Git's message reaches a log, so where the user's projects live is hidden."""
    stderr = (
        b"fatal: detected dubious ownership in repository at '/home/u/proj'\n"
        b"To add an exception, run git config --global --add safe.directory\n"
    )
    result = subprocess.CompletedProcess(("git",), 128, b"", stderr)

    failed = CaptureIgnoreCheckError.from_git(("rev-parse", "--show-toplevel"), result)

    assert str(failed.strerror) == (
        "git rev-parse exited 128: "
        "fatal: detected dubious ownership in repository at '<path>'"
    )
    assert failed.errno == errno.EIO


@pytest.mark.parametrize(
    "line",
    [
        "fatal: cannot open '/home/a b/my repo/.git/index'",
        'fatal: cannot open "/home/a b/my repo/.git/index"',
        "fatal: cannot open /home/a b/my repo/.git/index",
        "fatal: cannot open '/home/O'Brien/my repo/.git/index'",
        "fatal: unsafe repository ('/home/a b/my repo' is owned by someone else)",
        "fatal: not a git repository: /home/a b/my repo/.git",
    ],
)
def test_gits_failure_hides_every_part_of_an_absolute_path_with_spaces(
    line: str,
) -> None:
    """A path git quotes, or leaves bare, is hidden whole, spaces and all."""
    stderr = f"{line}\n".encode()
    result = subprocess.CompletedProcess(("git",), 128, b"", stderr)

    failed = CaptureIgnoreCheckError.from_git(("ls-files",), result)

    message = str(failed.strerror)
    assert "<path>" in message
    for leaked in ("/home", "a b", "Brien", "my repo", "repo/.git", "/.git/index"):
        assert leaked not in message


def test_gits_failure_keeps_a_relative_path() -> None:
    """A relative path says nothing about where the project lives."""
    stderr = b"fatal: .git/index: index file smaller than expected\n"
    result = subprocess.CompletedProcess(("git",), 128, b"", stderr)

    failed = CaptureIgnoreCheckError.from_git(("ls-files",), result)

    assert str(failed.strerror) == (
        "git ls-files exited 128: fatal: .git/index: index file smaller than expected"
    )


def test_a_real_permission_failure_keeps_its_errno_cause(tmp_path: Path) -> None:
    """A filesystem refusal stays EACCES, distinct from the missing ignore rule."""
    denied = PermissionError(errno.EACCES, "denied")

    with patch.object(CaptureDirectory, "open", side_effect=denied):
        result = CaptureFile(_request(tmp_path)).write()

    assert (result.outcome, result.cause) == (CaptureOutcome.FAILED, "EACCES")


def test_the_unignored_refusal_is_still_a_permission_error(tmp_path: Path) -> None:
    """Callers that handle ``OSError`` by errno keep treating it as EACCES."""
    _repository(tmp_path)

    with (
        pytest.raises(CaptureUnignoredError) as caught,
        CaptureDirectory(tmp_path).opened_for_write(_NAME),
    ):
        pass

    assert isinstance(caught.value, PermissionError)
    assert caught.value.errno == errno.EACCES
    assert CaptureDirectory.IGNORE in str(caught.value)
    assert str(tmp_path) not in str(caught.value)


def test_a_git_entry_git_does_not_accept_is_not_a_checkout(tmp_path: Path) -> None:
    """A ``.git`` that git refuses as a repository leaves the project outside git.

    Git decides what is a checkout; an empty ``.git`` directory with no
    repository above it is not one, so the capture is written and protected by
    its own marker, as for any project outside git.
    """
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)

    assert _write(project) is CaptureOutcome.WRITTEN
    assert (_captures(project) / _NAME).is_file()
    assert (_captures(project).parent / ".gitignore").is_file()


def test_a_repository_git_is_told_to_skip_keeps_its_tracked_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stray ``GIT_DIR`` in the writer's environment cannot hide the checkout."""
    _repository(tmp_path)
    _track(tmp_path, f"{CaptureDirectory.RELATIVE_PATH}/{_NAME}")
    monkeypatch.setenv("GIT_DIR", "/nonexistent")

    assert _write(tmp_path) is CaptureOutcome.FAILED
    assert (_captures(tmp_path) / _NAME).read_text() == "owner's file\n"


def test_a_repository_git_refuses_is_refused_not_treated_as_outside_git(
    tmp_path: Path,
) -> None:
    """A real repository git will not open is a checkout whose rules are unknown."""
    _repository(tmp_path)
    _track(tmp_path, f"{CaptureDirectory.RELATIVE_PATH}/{_NAME}")
    (tmp_path / ".git" / "HEAD").write_text("not a ref\n")

    assert _write(tmp_path) is CaptureOutcome.FAILED
    assert (_captures(tmp_path) / _NAME).read_text() == "owner's file\n"


def test_a_git_directory_that_lost_its_head_still_guards_its_index(
    tmp_path: Path,
) -> None:
    """An index that tracks the capture survives losing ``HEAD``.

    Without ``HEAD`` git will not open the directory, but the index still names
    what the owner tracks. The directory is the project's own repository whose
    rules are unknown, so the write is refused and the tracked file is kept.
    """
    _repository(tmp_path)
    _track(tmp_path, f"{CaptureDirectory.RELATIVE_PATH}/{_NAME}")
    (tmp_path / ".git" / "HEAD").unlink()

    result = CaptureFile(_request(tmp_path)).write()

    assert (result.outcome, result.cause) == (
        CaptureOutcome.FAILED,
        CaptureIgnoreCheckError.CAUSE,
    )
    assert (_captures(tmp_path) / _NAME).read_text() == "owner's file\n"


def test_an_empty_git_directory_does_not_hide_an_enclosing_checkout_git_cannot_open(
    tmp_path: Path,
) -> None:
    """An empty ``.git`` is no repository, so discovery goes on to the checkout above.

    The enclosing checkout lost its ``HEAD``: git will not open it, but its index
    still tracks the capture path. Its rules are unknown, so the write is refused
    exactly as if the empty directory were absent.
    """
    outer = tmp_path / "outer"
    outer.mkdir()
    project = outer / "project"
    (project / ".git").mkdir(parents=True)
    _repository(outer)
    _track(outer, f"project/{CaptureDirectory.RELATIVE_PATH}/{_NAME}")
    (outer / ".git" / "HEAD").unlink()

    result = CaptureFile(_request(project)).write()

    assert (result.outcome, result.cause) == (
        CaptureOutcome.FAILED,
        CaptureIgnoreCheckError.CAUSE,
    )
    assert (_captures(project) / _NAME).read_text() == "owner's file\n"


def test_a_git_fifo_is_not_a_repository_so_the_capture_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing can track a file through a FIFO, and git ignores it as a marker."""
    project = tmp_path / "project"
    project.mkdir()
    os.mkfifo(project / ".git")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    assert _write(project) is CaptureOutcome.WRITTEN
    assert (_captures(project) / _NAME).is_file()


def test_an_empty_git_file_is_refused_even_with_no_checkout_above(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git will not operate beside a ``.git`` file it cannot parse, nor look upward."""
    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").write_bytes(b"")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    result = CaptureFile(_request(project)).write()

    assert (result.outcome, result.cause) == (
        CaptureOutcome.FAILED,
        CaptureIgnoreCheckError.CAUSE,
    )
    assert not _captures(project).exists()


def test_an_empty_git_file_does_not_hide_the_checkout_above_it(
    tmp_path: Path,
) -> None:
    """The empty marker is refused, not skipped in favour of the checkout above."""
    _repository(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").write_bytes(b"")

    result = CaptureFile(_request(project)).write()

    assert (result.outcome, result.cause) == (
        CaptureOutcome.FAILED,
        CaptureIgnoreCheckError.CAUSE,
    )
    assert not _captures(project).exists()


def test_a_git_fifo_does_not_hide_an_enclosing_checkout_git_cannot_open(
    tmp_path: Path,
) -> None:
    """A device-like ``.git`` is skipped, so the damaged checkout above still guards."""
    outer = tmp_path / "outer"
    outer.mkdir()
    project = outer / "project"
    project.mkdir()
    os.mkfifo(project / ".git")
    _repository(outer)
    _track(outer, f"project/{CaptureDirectory.RELATIVE_PATH}/{_NAME}")
    (outer / ".git" / "HEAD").unlink()

    result = CaptureFile(_request(project)).write()

    assert (result.outcome, result.cause) == (
        CaptureOutcome.FAILED,
        CaptureIgnoreCheckError.CAUSE,
    )
    assert (_captures(project) / _NAME).read_text() == "owner's file\n"


def _broken_pointer(project: Path, kind: str) -> None:
    """Plant a ``.git`` symlink that cannot be followed."""
    if kind == "loop":
        (project / ".git").symlink_to(".git")
    else:
        (project / ".git").symlink_to(project / "missing")


@pytest.mark.parametrize("kind", ["loop", "missing"])
def test_a_broken_git_pointer_is_refused_with_no_checkout_above(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A pointer git cannot follow is a ``.git``: "outside git" would let it through."""
    project = tmp_path / "project"
    project.mkdir()
    _broken_pointer(project, kind)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    result = CaptureFile(_request(project)).write()

    assert (result.outcome, result.cause) == (
        CaptureOutcome.FAILED,
        CaptureIgnoreCheckError.CAUSE,
    )
    assert not _captures(project).exists()


@pytest.mark.parametrize("kind", ["loop", "missing"])
def test_a_broken_git_pointer_is_not_answered_by_an_ignoring_checkout_above(
    tmp_path: Path, kind: str
) -> None:
    """The repository above ignores captures, yet it must not vouch for the pointer."""
    outer = tmp_path / "outer"
    outer.mkdir()
    _repository(outer, ignore=".punt-labs/**/local\n")
    project = outer / "project"
    project.mkdir()
    _broken_pointer(project, kind)

    result = CaptureFile(_request(project)).write()

    assert (result.outcome, result.cause) == (
        CaptureOutcome.FAILED,
        CaptureIgnoreCheckError.CAUSE,
    )
    assert not _captures(project).exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can stat through any directory")
def test_a_git_pointer_into_an_unsearchable_directory_is_an_ignore_check_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EACCES while reading the marker is a refusal, not a generic write failure."""
    project = tmp_path / "project"
    project.mkdir()
    sealed = tmp_path / "sealed"
    (sealed / "inner").mkdir(parents=True)
    (project / ".git").symlink_to(sealed / "inner")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    sealed.chmod(0)
    try:
        result = CaptureFile(_request(project)).write()
    finally:
        sealed.chmod(0o755)

    assert (result.outcome, result.cause) == (
        CaptureOutcome.FAILED,
        CaptureIgnoreCheckError.CAUSE,
    )


def test_a_marker_check_that_raises_oserror_is_refused_when_raising(
    tmp_path: Path,
) -> None:
    """The verdict turns an OSError from the marker walk into the refusal."""
    denied = PermissionError(errno.EACCES, "denied")
    with (
        patch.object(GitMarker, "nearest", side_effect=denied),
        pytest.raises(CaptureIgnoreCheckError),
    ):
        CheckoutIgnore.covers(tmp_path, ("x",), include_parents=True, raising=True)


def test_a_marker_check_that_raises_oserror_is_not_covered_otherwise(
    tmp_path: Path,
) -> None:
    denied = PermissionError(errno.EACCES, "denied")
    with patch.object(GitMarker, "nearest", side_effect=denied):
        covered = CheckoutIgnore.covers(tmp_path, ("x",), include_parents=True)

    assert covered is False


def test_project_root_goes_past_an_empty_git_directory_to_the_checkout(
    tmp_path: Path,
) -> None:
    """With no Quarry config between them, git's own view of the checkout wins."""
    outer = tmp_path / "outer"
    outer.mkdir()
    _repository(outer)
    project = outer / "project"
    (project / ".git").mkdir(parents=True)

    assert CheckoutIgnore.project_root(project) == outer.resolve()


def test_an_empty_git_directory_in_a_checkout_is_outside_git_for_enablement(
    tmp_path: Path,
) -> None:
    """Enablement asks only about the project itself: an empty ``.git`` is not it."""
    outer = tmp_path / "outer"
    outer.mkdir()
    _repository(outer)
    project = outer / "project"
    (project / ".git").mkdir(parents=True)

    assert CaptureDirectory(project).is_ignored(_NAME) is None
    assert QuarryGitignore(project).ensure() is True
    rules = (project / ".gitignore").read_text().splitlines()
    assert CAPTURES_GITIGNORE_ENTRY in rules


def test_an_empty_git_directory_does_not_hide_a_tracked_capture_in_a_healthy_checkout(
    tmp_path: Path,
) -> None:
    """The checkout above is real and tracks the capture: the write is refused."""
    outer = tmp_path / "outer"
    outer.mkdir()
    project = outer / "project"
    (project / ".git").mkdir(parents=True)
    _repository(outer)
    _track(outer, f"project/{CaptureDirectory.RELATIVE_PATH}/{_NAME}")

    assert _write(project) is not CaptureOutcome.WRITTEN
    assert (_captures(project) / _NAME).read_text() == "owner's file\n"


def test_a_failed_git_probe_with_a_tracking_index_is_refused_not_outside_git(
    tmp_path: Path,
) -> None:
    """A ``.git`` without ``HEAD`` still holds the index that tracks the capture."""
    _repository(tmp_path)
    _track(tmp_path, f"{CaptureDirectory.RELATIVE_PATH}/{_NAME}")
    (tmp_path / ".git" / "HEAD").unlink()

    result = CaptureFile(_request(tmp_path)).write()

    assert (result.outcome, result.cause) == (
        CaptureOutcome.FAILED,
        CaptureIgnoreCheckError.CAUSE,
    )
    assert (_captures(tmp_path) / _NAME).read_text() == "owner's file\n"


def test_a_git_directory_holding_only_an_index_is_refused(tmp_path: Path) -> None:
    """Whatever a ``.git`` directory still holds, it is not "outside git"."""
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "index").write_bytes(b"DIRC")

    result = CaptureFile(_request(tmp_path)).write()

    assert (result.outcome, result.cause) == (
        CaptureOutcome.FAILED,
        CaptureIgnoreCheckError.CAUSE,
    )
    assert not _captures(tmp_path).exists()


def test_the_writers_own_excludes_leave_the_capture_ignored_for_the_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the writer's global excludes cover captures; the marker covers the owner."""
    project = tmp_path / "project"
    project.mkdir()
    _repository(project)
    writer = tmp_path / "writer"
    writer.mkdir()
    (writer / "excludes").write_text(".punt-labs/local/\n")
    (writer / ".gitconfig").write_text(f"[core]\n\texcludesFile = {writer}/excludes\n")
    monkeypatch.setenv("HOME", str(writer))

    assert _write(project) is CaptureOutcome.WRITTEN

    owner = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    owner |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    staged = subprocess.run(
        ["git", "add", "-A", "--dry-run"],
        cwd=project,
        env=owner,
        check=True,
        capture_output=True,
    )
    assert staged.stdout == b""


def test_a_tracked_capture_in_a_checkout_that_ignores_captures_is_refused(
    tmp_path: Path,
) -> None:
    _repository(tmp_path, ignore=".punt-labs/local/\n")
    _track(tmp_path, f"{CaptureDirectory.RELATIVE_PATH}/{_NAME}")

    assert _write(tmp_path) is CaptureOutcome.FAILED
    assert (_captures(tmp_path) / _NAME).read_text() == "owner's file\n"


def test_a_tracked_ignore_marker_is_refused(tmp_path: Path) -> None:
    """Ignore rules never cover a tracked path, so the marker must stay untracked."""
    _repository(tmp_path, ignore=".punt-labs/local/\n")
    _track(tmp_path, ".punt-labs/local/quarry/.gitignore", "/captures/\n/.gitignore\n")

    assert _write(tmp_path) is CaptureOutcome.FAILED
    assert not _captures(tmp_path).exists()


def test_capture_stays_ignored_after_git_init(tmp_path: Path) -> None:
    with patch.object(GitMarker, "nearest", return_value=None):
        assert _write(tmp_path) is CaptureOutcome.WRITTEN
        assert _write(tmp_path) is CaptureOutcome.WRITTEN

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)
    (_captures(tmp_path) / ".gitignore").write_text("*\n!.gitignore\n!session-*.md\n")
    assert _write(tmp_path, session_id="12345678") is CaptureOutcome.WRITTEN
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, capture_output=True)
    staged = subprocess.run(
        ["git", "ls-files"], cwd=tmp_path, check=True, capture_output=True
    )
    assert staged.stdout == b""
    assert (_captures(tmp_path) / _NAME).is_file()
    marker = _captures(tmp_path).parent / ".gitignore"
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600


def test_incomplete_ignore_marker_is_removed_and_capture_can_retry(
    tmp_path: Path,
) -> None:
    real_write = os.write
    opened: list[int] = []

    def short_write(fd: int, data: bytes) -> int:
        if data != b"/captures/\n/.gitignore\n":
            return real_write(fd, data)
        opened.append(fd)
        return real_write(fd, data[:1])

    with patch.object(GitMarker, "nearest", return_value=None):
        with patch("os.write", short_write):
            assert _write(tmp_path) is CaptureOutcome.FAILED

        parent = _captures(tmp_path).parent
        assert list(parent.iterdir()) == []
        assert len(opened) == 1
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(opened[0])
        assert _write(tmp_path) is CaptureOutcome.WRITTEN


def test_capture_keeps_the_same_root_after_ignore_check(tmp_path: Path) -> None:
    checked = tmp_path / "checked"
    unchecked = tmp_path / "unchecked"
    for root in (checked, unchecked):
        root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=root, check=True, capture_output=True)
    (checked / ".gitignore").write_text(".punt-labs/local/\n")
    alias = tmp_path / "alias"
    alias.symlink_to(checked)
    covers = CheckoutIgnore.covers

    def check_then_retarget(
        root: Path,
        paths: tuple[str, ...],
        *,
        include_parents: bool,
        private: tuple[str, ...] = (),
        raising: bool = False,
    ) -> bool | None:
        ignored = covers(
            root,
            paths,
            include_parents=include_parents,
            private=private,
            raising=raising,
        )
        alias.unlink()
        alias.symlink_to(unchecked)
        return ignored

    with patch.object(CheckoutIgnore, "covers", check_then_retarget):
        assert _write(alias) is CaptureOutcome.WRITTEN

    assert (_captures(checked) / _NAME).is_file()
    assert not (_captures(unchecked) / _NAME).exists()


def _request(root: Path, *, session_id: str = "abcd1234ef") -> CaptureRequest:
    return CaptureRequest(
        project_dir=root,
        session_id=session_id,
        timestamp="2026-07-11T00:00:00Z",
        artifacts=_EMPTY_ARTIFACTS,
        text="the conversation",
        label="pre-compact",
    )


def _write(root: Path, **kwargs: str) -> CaptureOutcome:
    return CaptureFile(_request(root, **kwargs)).write().outcome


def _content(root: Path) -> str:
    return _request(root).scrubbed_content()


def _captures(root: Path) -> Path:
    return root.joinpath(*CaptureDirectory.RELATIVE)


def _prepared(root: Path) -> None:
    """Create the captures directory and its ignore marker, as a first write does.

    Publishing the marker uses the same calls a capture write does (``open``
    with ``O_EXCL``, ``fsync``, ``unlink``).  A test that patches one of them to
    fail the capture write prepares the directory first, unpatched, so the
    patch reaches the capture and not the marker.
    """
    os.close(CaptureDirectory(root).open(create=True, protect=True))


def _repository(root: Path, *, ignore: str = "") -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, capture_output=True)
    if ignore:
        (root / ".gitignore").write_text(ignore)


def _place(root: Path, monkeypatch: pytest.MonkeyPatch, *, in_git: bool) -> None:
    """Make *root* an ignoring checkout, or keep git from finding any checkout.

    tmp_path may itself sit inside a checkout, so "outside git" sets a ceiling
    above it and proves git now finds no repository, rather than assuming it.
    """
    if in_git:
        _repository(root, ignore=".punt-labs/local/\n")
        return
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(root.parent.parent))
    found = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--git-dir"],
        check=False,
        capture_output=True,
    )
    assert found.returncode != 0, found.stdout


def _track(root: Path, relative: str, content: str = "owner's file\n") -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    subprocess.run(
        ["git", "add", "-f", "--", relative],
        cwd=root,
        check=True,
        capture_output=True,
    )


def _victim(tmp_path: Path) -> Path:
    victim = tmp_path / "victim"
    victim.mkdir()
    return victim


def test_a_capture_is_written_owner_only_whatever_the_umask(tmp_path: Path) -> None:
    old = os.umask(0)
    try:
        assert _write(tmp_path) is CaptureOutcome.WRITTEN
    finally:
        os.umask(old)

    target = _captures(tmp_path) / _NAME
    assert target.read_text() == _content(tmp_path)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_an_existing_world_readable_capture_becomes_owner_only(tmp_path: Path) -> None:
    target = _captures(tmp_path) / _NAME
    target.parent.mkdir(parents=True)
    target.write_text("old")
    target.chmod(0o644)

    _write(tmp_path)

    assert target.read_text() == _content(tmp_path)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_the_temp_file_is_owner_only_and_locked_while_it_is_written(
    tmp_path: Path,
) -> None:
    seen: list[tuple[int, bool]] = []
    real_fsync = os.fsync

    def inspecting(fd: int) -> None:
        for temp in _captures(tmp_path).glob(".session-*.tmp"):
            probe = os.open(temp, os.O_RDONLY)
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = False
            except BlockingIOError:
                locked = True
            finally:
                os.close(probe)
            seen.append((stat.S_IMODE(temp.stat().st_mode), locked))
        real_fsync(fd)

    old = os.umask(0)
    try:
        with patch("os.fsync", inspecting):
            _write(tmp_path)
    finally:
        os.umask(old)

    assert seen
    assert set(seen) == {(0o600, True)}


def test_a_symlink_at_the_target_is_refused_and_not_followed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    victim = _victim(tmp_path) / "precious.txt"
    victim.write_text("precious")
    target = _captures(tmp_path) / _NAME
    target.parent.mkdir(parents=True)
    target.symlink_to(victim)

    with caplog.at_level(logging.WARNING, logger="quarry.capture_file"):
        outcome = _write(tmp_path)

    assert outcome is CaptureOutcome.SYMLINK
    assert victim.read_text() == "precious"
    assert target.is_symlink()
    assert "symlink" in caplog.text
    assert _NAME in caplog.text


def test_a_dangling_symlink_at_the_target_is_refused_too(tmp_path: Path) -> None:
    target = _captures(tmp_path) / _NAME
    target.parent.mkdir(parents=True)
    target.symlink_to(tmp_path / "nowhere")

    assert _write(tmp_path) is CaptureOutcome.SYMLINK
    assert not (tmp_path / "nowhere").exists()


_IN_AND_OUT_OF_GIT = pytest.mark.parametrize(
    "in_git", [False, True], ids=["outside-git", "ignoring-checkout"]
)


@_IN_AND_OUT_OF_GIT
def test_a_symlinked_captures_directory_is_refused_and_nothing_lands_outside(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    *,
    in_git: bool,
) -> None:
    """Git cannot see past the link, so the symlink is reported, not .gitignore."""
    elsewhere = _victim(tmp_path)
    root = tmp_path / "project"
    quarry_dir = root / ".punt-labs" / "local" / "quarry"
    quarry_dir.mkdir(parents=True)
    (quarry_dir / "captures").symlink_to(elsewhere)
    _place(root, monkeypatch, in_git=in_git)

    with caplog.at_level(logging.WARNING, logger="quarry.capture_file"):
        outcome = _write(root)

    assert outcome is CaptureOutcome.SYMLINK
    assert list(elsewhere.iterdir()) == []
    assert ".gitignore" not in caplog.text


@_IN_AND_OUT_OF_GIT
def test_a_symlinked_ancestor_is_refused_and_nothing_lands_outside(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    *,
    in_git: bool,
) -> None:
    """A link above the captures directory is the same refusal as one at it."""
    elsewhere = _victim(tmp_path)
    (elsewhere / "local" / "quarry" / "captures").mkdir(parents=True)
    root = tmp_path / "project"
    root.mkdir()
    (root / ".punt-labs").symlink_to(elsewhere)
    _place(root, monkeypatch, in_git=in_git)

    with caplog.at_level(logging.WARNING, logger="quarry.capture_file"):
        outcome = _write(root)

    assert outcome is CaptureOutcome.SYMLINK
    assert list((elsewhere / "local" / "quarry" / "captures").iterdir()) == []
    assert ".gitignore" not in caplog.text


def test_a_project_root_reached_through_a_symlink_is_fine(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)

    assert _write(link) is CaptureOutcome.WRITTEN
    assert (_captures(real) / _NAME).read_text() == _content(real)


def test_a_symlink_planted_after_the_check_is_replaced_never_written_through(
    tmp_path: Path,
) -> None:
    victim = _victim(tmp_path) / "precious.txt"
    victim.write_text("precious")
    target = _captures(tmp_path) / _NAME
    real_rename = os.rename

    def plants_then_renames(src: str, dst: str, **kwargs: int) -> None:
        (target.parent / dst).symlink_to(victim)  # the attacker's move, in the gap
        real_rename(src, dst, **kwargs)

    with patch("os.rename", plants_then_renames):
        assert _write(tmp_path) is CaptureOutcome.WRITTEN

    assert victim.read_text() == "precious"
    assert not target.is_symlink()
    assert target.read_text() == _content(tmp_path)


def test_a_directory_swapped_for_a_symlink_after_it_was_opened_is_not_followed(
    tmp_path: Path,
) -> None:
    elsewhere = _victim(tmp_path)
    real_open = CaptureDirectory.open

    def opens_then_swaps(
        self: CaptureDirectory, *, create: bool, protect: bool = False
    ) -> int:
        fd = real_open(self, create=create, protect=protect)
        captures = _captures(tmp_path)
        captures.rename(tmp_path / "moved")
        captures.symlink_to(elsewhere)  # the attacker's move, after the open
        return fd

    with patch.object(CaptureDirectory, "open", opens_then_swaps):
        _write(tmp_path)

    assert list(elsewhere.iterdir()) == []  # the write went through the descriptor
    assert (tmp_path / "moved" / _NAME).read_text() == _content(tmp_path)


def test_the_directory_is_synced_after_the_rename(tmp_path: Path) -> None:
    _prepared(tmp_path)
    events: list[str] = []
    real_fsync = os.fsync
    real_rename = os.rename

    def fsync(fd: int) -> None:
        events.append("fsync-dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "fsync")
        real_fsync(fd)

    def rename(src: str, dst: str, **kwargs: int) -> None:
        events.append("rename")
        real_rename(src, dst, **kwargs)

    with patch("os.fsync", fsync), patch("os.rename", rename):
        _write(tmp_path)

    assert events == ["fsync", "rename", "fsync-dir"]


def test_a_directory_that_cannot_be_synced_is_a_warning_not_a_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    real_fsync = os.fsync

    def fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EIO, "I/O error")
        real_fsync(fd)

    with (
        patch("os.fsync", fsync),
        caplog.at_level(logging.WARNING, logger="quarry.capture_file"),
    ):
        outcome = _write(tmp_path)

    assert outcome is CaptureOutcome.WRITTEN  # the capture is on disk
    assert (_captures(tmp_path) / _NAME).read_text() == _content(tmp_path)
    assert "EIO" in caplog.text


def test_a_write_that_fails_is_a_failed_outcome_and_leaves_no_temp_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _prepared(tmp_path)
    detail = "/home/me/secret no space"

    def fails(_fd: int) -> None:
        raise OSError(errno.ENOSPC, detail)

    with (
        patch("os.fsync", fails),
        caplog.at_level(logging.ERROR, logger="quarry.capture_file"),
    ):
        outcome = _write(tmp_path)

    assert outcome is CaptureOutcome.FAILED
    assert list(_captures(tmp_path).iterdir()) == []
    assert "OSError" in caplog.text
    assert "secret" not in caplog.text  # class and frames, never the message


def test_the_descriptor_is_closed_when_fdopen_raises(tmp_path: Path) -> None:
    _prepared(tmp_path)
    opened: list[int] = []
    real_open = os.open

    def recording(
        path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        if flags & os.O_EXCL:
            opened.append(fd)
        return fd

    with (
        patch("os.open", recording),
        patch("os.fdopen", side_effect=OSError(errno.EMFILE, "too many")),
    ):
        assert _write(tmp_path) is CaptureOutcome.FAILED

    assert len(opened) == 1
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(opened[0])
    assert list(_captures(tmp_path).iterdir()) == []


def test_nothing_to_capture_creates_nothing(tmp_path: Path) -> None:
    assert _write(tmp_path, session_id="") is CaptureOutcome.EMPTY
    assert not (tmp_path / ".punt-labs").exists()


def test_a_failed_write_names_the_capture_and_carries_its_cause(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _prepared(tmp_path)
    detail = "/home/me/secret no space"

    def fails(_fd: int) -> None:
        raise OSError(errno.ENOSPC, detail)

    with (
        patch("os.fsync", fails),
        caplog.at_level(logging.ERROR, logger="quarry.capture_file"),
    ):
        result = CaptureFile(_request(tmp_path)).write()

    assert (result.outcome, result.cause) == (CaptureOutcome.FAILED, "ENOSPC")
    assert _NAME in caplog.text  # which capture, so the line is actionable
    assert "ENOSPC" in caplog.text  # the errno the redacted failure names
    assert "secret" not in caplog.text


def test_a_filesystem_that_cannot_lock_still_gets_the_capture(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    CaptureTemp._warn_unlocked.cache_clear()  # warned once per cause, per process

    with (
        patch("fcntl.flock", side_effect=OSError(errno.ENOLCK, "no locks")),
        caplog.at_level(logging.WARNING, logger="quarry.capture_temp"),
    ):
        assert _write(tmp_path) is CaptureOutcome.WRITTEN
        assert _write(tmp_path, session_id="feed0001ef") is CaptureOutcome.WRITTEN

    assert (_captures(tmp_path) / _NAME).is_file()
    [warning] = caplog.records  # once, not once per capture
    assert "ENOLCK" in warning.getMessage()
    assert str(_captures(tmp_path)) in warning.getMessage()  # names the directory


def test_an_unexpected_lock_failure_still_fails_the_write(tmp_path: Path) -> None:
    with patch("fcntl.flock", side_effect=OSError(errno.EIO, "io")):
        assert _write(tmp_path) is CaptureOutcome.FAILED

    assert list(_captures(tmp_path).iterdir()) == []


def test_a_temp_file_that_cannot_be_removed_is_a_debug_line_not_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _prepared(tmp_path)

    def fails(_fd: int) -> None:
        raise OSError(errno.ENOSPC, "no space")

    with (
        patch("os.fsync", fails),
        patch("os.unlink", side_effect=OSError(errno.EACCES, "denied")),
        caplog.at_level(logging.DEBUG, logger="quarry.capture_temp"),
    ):
        assert _write(tmp_path) is CaptureOutcome.FAILED

    [record] = [r for r in caplog.records if r.name == "quarry.capture_temp"]
    assert record.levelno == logging.DEBUG
    assert "EACCES" in record.getMessage()


def test_a_level_that_is_a_file_is_refused_as_a_non_directory(tmp_path: Path) -> None:
    (tmp_path / ".punt-labs").write_text("a file")

    assert _write(tmp_path) is CaptureOutcome.SYMLINK
    assert CaptureOutcome.SYMLINK.value == (
        "capture refused: symlink or non-directory in path"
    )


def test_an_unlocked_write_is_reported_in_its_result(tmp_path: Path) -> None:
    CaptureTemp._warn_unlocked.cache_clear()
    with patch("fcntl.flock", side_effect=OSError(errno.EOPNOTSUPP, "no locks")):
        unlocked = CaptureFile(_request(tmp_path)).write()
    locked = CaptureFile(_request(tmp_path, session_id="feed0001ef")).write()

    assert (unlocked.outcome, unlocked.unlocked) == (CaptureOutcome.WRITTEN, True)
    assert (locked.outcome, locked.unlocked) == (CaptureOutcome.WRITTEN, False)


def test_a_bad_descriptor_is_a_bug_not_an_unlockable_filesystem(
    tmp_path: Path,
) -> None:
    with patch("fcntl.flock", side_effect=OSError(errno.EBADF, "bad fd")):
        result = CaptureFile(_request(tmp_path)).write()

    assert (result.outcome, result.cause) == (CaptureOutcome.FAILED, "EBADF")
    assert list(_captures(tmp_path).iterdir()) == []
