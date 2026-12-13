"""Tests for ShadowRepo: the allowlist .gitignore (bug class 1), the nested repo
staying invisible to the parent, the two fail-closed bootstrap gates including
refuse-parent-tracked with the history-purge remediation (bug class 5 / B3), and
visibility resolution via gh (bug class 4)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from quarry.shadow._git import GitRunner
from quarry.shadow.config import ShadowConfig
from quarry.shadow.repo import PARENT_TRACKED_REMEDIATION, ShadowRepo
from quarry.shadow.rescrub import CaptureReScrubber
from quarry.shadow.sync import CaptureSync
from quarry.shadow.visibility import Visibility
from tests.inert_git import INERT_KINDS, plant_inert_git

_CAPTURES = (".punt-labs", "local", "quarry", "captures")


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "test@example.com")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _public_repo(tmp_path: Path, *, ignore_captures: bool = True) -> Path:
    """Init a public repo; gitignore its captures dir unless asked otherwise."""
    repo = tmp_path / "public"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "README.md").write_text("public repo\n")
    if ignore_captures:
        (repo / ".gitignore").write_text(".punt-labs/**/local\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    _git(tmp_path, "init", "-b", "main", "--bare", str(tmp_path / "fixture.git"))
    return repo


def _repo(public: Path, remote: str | None = None) -> ShadowRepo:
    if remote is None:
        fixture = public.parent / "fixture.git"
        remote = str(fixture) if fixture.is_dir() else "git@h:o/r-quarry.git"
    return ShadowRepo(public, remote)


def _tracked_files(captures: Path) -> list[str]:
    out = subprocess.run(
        ["git", "ls-files"], cwd=captures, capture_output=True, text=True, check=True
    )
    return sorted(out.stdout.splitlines())


_PARENT_ORIGIN = "https://example.test/org/proj.git"


def _parent_origin(public: Path) -> str:
    out = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=public,
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def _parent_with_origin(tmp_path: Path) -> Path:
    public = _public_repo(tmp_path)
    _git(public, "remote", "add", "origin", _PARENT_ORIGIN)
    _repo(public).captures_dir.mkdir(parents=True)
    return public


class TestUnusableGitEntryInCaptures:
    """A ``.git`` in captures that is no repository must never redirect the parent."""

    @pytest.mark.parametrize("kind", INERT_KINDS)
    def test_an_inert_entry_leaves_the_parents_origin_alone(
        self, tmp_path: Path, kind: str
    ) -> None:
        public = _parent_with_origin(tmp_path)
        repo = _repo(public)
        plant_inert_git(repo.captures_dir, kind)

        repo.bootstrap()

        assert _parent_origin(public) == _PARENT_ORIGIN

    @pytest.mark.parametrize("kind", INERT_KINDS)
    def test_an_inert_entry_is_not_an_initialized_repository(
        self, tmp_path: Path, kind: str
    ) -> None:
        public = _parent_with_origin(tmp_path)
        repo = _repo(public)
        plant_inert_git(repo.captures_dir, kind)

        assert not repo.is_initialized

    @pytest.mark.parametrize("kind", [*INERT_KINDS, "none"])
    def test_an_exported_git_dir_leaves_the_parents_origin_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
    ) -> None:
        """``GIT_DIR`` must not make git answer for the parent for the runner."""
        public = _parent_with_origin(tmp_path)
        repo = _repo(public)
        if kind != "none":
            plant_inert_git(repo.captures_dir, kind)
        monkeypatch.setenv("GIT_DIR", str(public / ".git"))

        repo.bootstrap()

        monkeypatch.delenv("GIT_DIR")
        assert _parent_origin(public) == _PARENT_ORIGIN

    def test_a_linked_worktree_of_the_parent_is_not_an_own_repository(
        self, tmp_path: Path
    ) -> None:
        """``git worktree add`` shares the parent's config; origin must not move."""
        public = _parent_with_origin(tmp_path)
        repo = _repo(public)
        repo.captures_dir.rmdir()
        _git(public, "worktree", "add", "-q", str(repo.captures_dir), "-b", "caps")

        refused = not repo.bootstrap()

        assert (refused, _parent_origin(public)) == (True, _PARENT_ORIGIN)

    def test_a_live_link_to_the_parents_git_directory_is_not_an_own_repository(
        self, tmp_path: Path
    ) -> None:
        """A followable ``.git`` link makes git report captures as its work tree."""
        public = _parent_with_origin(tmp_path)
        repo = _repo(public)
        (repo.captures_dir / ".git").symlink_to(public / ".git")

        refused = not repo.bootstrap()

        assert (refused, _parent_origin(public)) == (True, _PARENT_ORIGIN)

    def test_a_directory_that_vanishes_during_the_check_is_a_refusal(
        self, tmp_path: Path
    ) -> None:
        public = _parent_with_origin(tmp_path)
        repo = _repo(public)

        with patch.object(Path, "samefile", side_effect=FileNotFoundError):
            refused = not repo.bootstrap()

        assert refused

    @pytest.mark.parametrize("target", [".git", "missing"])
    def test_a_dead_pointer_leaves_the_parents_origin_alone(
        self, tmp_path: Path, target: str
    ) -> None:
        public = _parent_with_origin(tmp_path)
        repo = _repo(public)
        (repo.captures_dir / ".git").symlink_to(target)

        refused = not repo.bootstrap()

        assert (refused, _parent_origin(public)) == (True, _PARENT_ORIGIN)


class TestBootstrapGates:
    def test_fresh_shadow_cannot_stage_when_remote_history_is_unknown(
        self, tmp_path: Path
    ) -> None:
        public = _public_repo(tmp_path)
        config = ShadowConfig(
            enabled=True,
            remote=str(tmp_path / "unreachable.git"),
            acknowledge_unverified=True,
        )
        repo = _repo(public, config.remote)
        repo.captures_dir.mkdir(parents=True)
        (repo.captures_dir / "session-offline.md").write_text("capture while offline\n")
        sync = CaptureSync(public, config, repo, CaptureReScrubber(repo.captures_dir))

        result = sync.run()

        assert result.aborted_reason == "bootstrap-refused"
        assert not result.committed
        assert _tracked_files(repo.captures_dir) == []

    def test_fresh_shadow_does_not_stage_deletions_from_populated_remote(
        self, tmp_path: Path
    ) -> None:
        remote = tmp_path / "remote.git"
        _git(tmp_path, "init", "-b", "main", "--bare", str(remote))
        public = _public_repo(tmp_path)
        old_checkout = tmp_path / "old"
        old_checkout.mkdir()
        _git(old_checkout, "init", "-b", "main")
        (old_checkout / "session-old.md").write_text("previous capture\n")
        _git(old_checkout, "add", "-A")
        _git(old_checkout, "commit", "-m", "old capture")
        _git(old_checkout, "push", str(remote), "main")
        config = ShadowConfig(
            enabled=True, remote=str(remote), acknowledge_unverified=True
        )
        repo = _repo(public, config.remote)
        sync = CaptureSync(public, config, repo, CaptureReScrubber(repo.captures_dir))

        result = sync.run()

        assert result.aborted_reason == "bootstrap-refused"
        _git(remote, "cat-file", "-e", "main:session-old.md")
        assert _tracked_files(repo.captures_dir) == []

    def test_fresh_shadow_can_switch_from_a_populated_to_an_empty_remote(
        self, tmp_path: Path
    ) -> None:
        public = _public_repo(tmp_path)
        populated = tmp_path / "populated.git"
        empty = tmp_path / "empty.git"
        for remote in (populated, empty):
            _git(tmp_path, "init", "-b", "main", "--bare", str(remote))
        _git(public, "push", str(populated), "main")

        assert not _repo(public, str(populated)).bootstrap()
        assert _repo(public, str(empty)).bootstrap()

    def test_fetch_prunes_branches_without_pruning_local_tags(
        self, tmp_path: Path
    ) -> None:
        public = _public_repo(tmp_path)
        remote = tmp_path / "remote.git"
        _git(tmp_path, "init", "-b", "main", "--bare", str(remote))
        repo = _repo(public, str(remote))
        assert repo.bootstrap()
        _git(repo.captures_dir, "commit", "--allow-empty", "-m", "local")
        _git(repo.captures_dir, "tag", "local-only")
        _git(repo.captures_dir, "config", "fetch.pruneTags", "true")

        assert repo.bootstrap()
        _git(repo.captures_dir, "rev-parse", "--verify", "refs/tags/local-only")

    def test_refuses_when_not_ignored(self, tmp_path: Path) -> None:
        public = _public_repo(tmp_path, ignore_captures=False)
        repo = _repo(public)
        assert repo.bootstrap() is False
        assert not repo.captures_dir.joinpath(".git").exists()

    def test_refuses_parent_tracked_captures(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # A capture committed into the public repo BEFORE the gitignore rule.
        public = tmp_path / "public"
        public.mkdir()
        _git(public, "init", "-b", "main")
        captures = public.joinpath(*_CAPTURES)
        captures.mkdir(parents=True)
        (captures / "session-old.md").write_text("leaked capture\n")
        _git(public, "add", "-A")
        _git(public, "commit", "-m", "committed a capture")
        # Now add the gitignore (does NOT untrack the already-committed file).
        (public / ".gitignore").write_text(".punt-labs/**/local\n")
        _git(public, "add", ".gitignore")
        _git(public, "commit", "-m", "ignore captures")

        repo = _repo(public)
        tracked = repo.parent_tracked_captures()
        assert any("session-old.md" in str(p) for p in tracked)
        with caplog.at_level("WARNING"):
            assert repo.bootstrap() is False
        assert not captures.joinpath(".git").exists()
        # Remediation must name both git rm --cached AND the history purge caveat.
        assert "git rm --cached" in PARENT_TRACKED_REMEDIATION
        assert "filter-repo" in PARENT_TRACKED_REMEDIATION
        assert "force-push" in PARENT_TRACKED_REMEDIATION

    def test_parent_tracked_captures_raises_on_enumeration_failure(
        self, tmp_path: Path
    ) -> None:
        # INSIDE a work tree a non-zero git ls-files is an enumeration FAILURE,
        # not "tracks none": parent_tracked_captures raises (fail-CLOSED) rather
        # than returning []. rev-parse reports the work tree; ls-files fails.
        public = _public_repo(tmp_path)
        repo = _repo(public)

        def fake_run(runner: GitRunner, argv: list[str]) -> tuple[int, str]:
            if "rev-parse" in argv:
                return 0, "true"
            return 1, ""  # ls-files fails inside the work tree

        with (
            patch.object(GitRunner, "run", autospec=True, side_effect=fake_run),
            pytest.raises(RuntimeError, match="git ls-files exited 1"),
        ):
            repo.parent_tracked_captures()

    def test_parent_tracked_captures_benign_outside_work_tree(
        self, tmp_path: Path
    ) -> None:
        # Outside a git work tree there is no parent checkout that could track a
        # capture, so enumeration is benign: return [] rather than raising, and
        # never even reach ls-files. rev-parse reports "not a work tree"; the
        # ls-files stub would report a capture if it were (wrongly) reached.
        repo = _repo(tmp_path)

        def fake_run(runner: GitRunner, argv: list[str]) -> tuple[int, str]:
            if "rev-parse" in argv:
                return 128, ""  # git: fatal: not a git repository
            return 0, "session-x.md"  # ls-files must never be reached

        with patch.object(GitRunner, "run", autospec=True, side_effect=fake_run):
            assert repo.parent_in_work_tree() is False
            assert repo.parent_tracked_captures() == []

    def test_bootstrap_refuses_on_enumeration_failure(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # git ls-files failing while the captures dir IS gitignored must refuse
        # (return False, never init) — a blind enumeration could hide an
        # already-tracked leak, so bootstrap fails closed instead of crashing.
        public = _public_repo(tmp_path)
        repo = _repo(public)
        real_run = GitRunner.run

        def fake_run(runner: GitRunner, argv: list[str]) -> tuple[int, str]:
            if "ls-files" in argv:
                return 1, ""
            return real_run(runner, argv)

        with (
            patch.object(GitRunner, "run", autospec=True, side_effect=fake_run),
            caplog.at_level("WARNING"),
        ):
            assert repo.bootstrap() is False
        assert not repo.captures_dir.joinpath(".git").exists()
        assert "cannot verify parent-tracked captures" in caplog.text

    def test_refuses_when_no_remote(self, tmp_path: Path) -> None:
        public = _public_repo(tmp_path)
        repo = _repo(public, remote="")
        # No configured remote and no git origin to derive from -> refuse.
        assert repo.bootstrap() is False


class TestBootstrapCreatesNestedRepo:
    def test_bootstrap_absent_inits_and_allowlists(self, tmp_path: Path) -> None:
        public = _public_repo(tmp_path)
        repo = _repo(public)
        assert repo.bootstrap() is True
        assert repo.captures_dir.joinpath(".git").exists()
        gitignore = repo.captures_dir.joinpath(".gitignore").read_text()
        assert gitignore == "*\n!.gitignore\n!session-*.md\n"

    def test_nested_git_invisible_to_parent(self, tmp_path: Path) -> None:
        public = _public_repo(tmp_path)
        repo = _repo(public)
        repo.bootstrap()
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=public,
            capture_output=True,
            text=True,
            check=True,
        )
        # The parent never sees the captures dir, and no gitlink/.gitmodules.
        assert "captures" not in status.stdout
        assert not (public / ".gitmodules").exists()

    def test_allowlist_excludes_non_md(self, tmp_path: Path) -> None:
        public = _public_repo(tmp_path)
        repo = _repo(public)
        repo.bootstrap()
        captures = repo.captures_dir
        (captures / "notes.txt").write_text("stray PII /Users/jim/x\n")
        (captures / "debug.log").write_text("more PII a@b.com\n")
        (captures / "session-keep.md").write_text("kept\n")

        repo.stage()
        repo.commit()

        tracked = _tracked_files(captures)
        assert tracked == [".gitignore", "session-keep.md"]


class TestStagedCaptures:
    def test_stage_returns_true_on_success(self, tmp_path: Path) -> None:
        public = _public_repo(tmp_path)
        repo = _repo(public)
        repo.bootstrap()
        (repo.captures_dir / "session-a.md").write_text("clean\n")
        assert repo.stage() is True

    def test_staged_captures_reads_index_blobs(self, tmp_path: Path) -> None:
        public = _public_repo(tmp_path)
        repo = _repo(public)
        repo.bootstrap()
        (repo.captures_dir / "session-a.md").write_text("hello\n")
        (repo.captures_dir / "notes.txt").write_text("ignored\n")
        repo.stage()
        staged = repo.staged_captures()
        # Only session-*.md is staged (allowlist) and read from the index.
        assert set(staged) == {"session-a.md"}
        assert "hello" in staged["session-a.md"]

    def test_staged_captures_empty_when_nothing_staged(self, tmp_path: Path) -> None:
        public = _public_repo(tmp_path)
        repo = _repo(public)
        repo.bootstrap()
        assert repo.staged_captures() == {}

    def test_staged_blob_is_byte_exact_not_stripped(self, tmp_path: Path) -> None:
        # The commit-time fixed-point gate must verify the EXACT bytes a commit
        # ships. A staged blob is read with strip=False, so trailing whitespace
        # that git preserves verbatim in the blob reaches verify_staged_clean
        # intact instead of being trimmed to a different byte string. Stripping
        # here would let the gate verify content the commit does not actually
        # ship. Under the old stripping behavior this blob would read
        # "clean capture" (!= the committed bytes); byte-exact keeps it whole.
        public = _public_repo(tmp_path)
        repo = _repo(public)
        repo.bootstrap()
        content = "clean capture\n\n  \n"  # significant trailing whitespace
        (repo.captures_dir / "session-a.md").write_text(content)
        repo.stage()
        staged = repo.staged_captures()
        assert staged["session-a.md"] == content

    def test_staged_blob_trailing_whitespace_reaches_verify(
        self, tmp_path: Path
    ) -> None:
        # The exact bytes staged_captures returns are what verify_staged_clean
        # checks: a scrubber fixed point differing from its stripped form only by
        # trailing whitespace must be seen whole, so the guard verifies the
        # committed bytes rather than a trimmed copy.
        public = _public_repo(tmp_path)
        repo = _repo(public)
        repo.bootstrap()
        content = "already scrubbed capture\n\n"
        (repo.captures_dir / "session-a.md").write_text(content)
        repo.stage()
        rescrubber = CaptureReScrubber(repo.captures_dir)
        staged = repo.staged_captures()
        assert staged["session-a.md"] == content
        # A whitespace-invariant scrub leaves the exact bytes a fixed point.
        assert rescrubber.verify_staged_clean(staged) == []


def _fail_git_show(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every ``git show`` exit non-zero while other git/gh calls run for real.

    Simulates the git-level inconsistency where ``ls-files`` reports a staged
    path but ``git show :<rel>`` then cannot read it.
    """
    original = GitRunner.run

    def fake_run(
        self: GitRunner, argv: list[str], *, strip: bool = True
    ) -> tuple[int, str]:
        if argv[:2] == ["git", "show"]:
            return 1, ""
        return original(self, argv, strip=strip)

    monkeypatch.setattr(GitRunner, "run", fake_run)


class TestStagedBlobFailClosed:
    def test_staged_captures_raises_when_show_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ls-files reports the file (it IS in the index); a failing git show is a
        # git-level inconsistency, so staged_captures raises instead of silently
        # dropping the path from the fixed-point check.
        public = _public_repo(tmp_path)
        repo = _repo(public)
        repo.bootstrap()
        (repo.captures_dir / "session-x.md").write_text("clean\n")
        repo.stage()
        _fail_git_show(monkeypatch)
        with pytest.raises(RuntimeError):
            repo.staged_captures()

    def test_unreadable_staged_blob_aborts_capture_sync(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A staged blob git show cannot read must abort the gate fail-closed:
        # no commit, no push — never a silent drop that ships an un-verified blob.
        public = _public_repo(tmp_path)
        repo = _repo(public)
        repo.bootstrap()
        (repo.captures_dir / "session-x.md").write_text("clean capture\n")
        repo.stage()
        _fail_git_show(monkeypatch)
        config = ShadowConfig(
            enabled=True,
            remote="git@h:o/r-quarry.git",
            acknowledge_unverified=True,
        )
        sync = CaptureSync(public, config, repo, CaptureReScrubber(repo.captures_dir))
        result = sync.run(fail_open=True)
        assert result.pushed is False
        assert result.committed is False


def _fail_ls_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the capture-enumerating ``git ls-files`` exit non-zero.

    Simulates a git-level enumeration failure (repo corruption, transient
    error) while every other git/gh call runs for real, so an enumeration
    failure never masquerades as "no captures staged".
    """
    original = GitRunner.run

    def fake_run(
        self: GitRunner, argv: list[str], *, strip: bool = True
    ) -> tuple[int, str]:
        if argv[:3] == ["git", "ls-files", "-z"]:
            return 1, ""
        return original(self, argv, strip=strip)

    monkeypatch.setattr(GitRunner, "run", fake_run)


class TestStagedCapturesEnumerationFailClosed:
    def test_staged_captures_raises_when_ls_files_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A failed enumeration is not "no captures": staged blobs may exist that
        # git could not report, so staged_captures raises rather than returning
        # an empty mapping that would pass verification vacuously.
        public = _public_repo(tmp_path)
        repo = _repo(public)
        repo.bootstrap()
        (repo.captures_dir / "session-x.md").write_text("clean\n")
        repo.stage()
        _fail_ls_files(monkeypatch)
        with pytest.raises(RuntimeError):
            repo.staged_captures()

    def test_zero_capture_enumeration_returns_empty(self, tmp_path: Path) -> None:
        # ls-files succeeding with no captures (exit 0, empty) is the safe case:
        # an empty index has nothing to verify, so an empty mapping is correct.
        public = _public_repo(tmp_path)
        repo = _repo(public)
        repo.bootstrap()
        assert repo.staged_captures() == {}

    def test_enumeration_failure_aborts_capture_sync(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A failed enumeration must abort the gate fail-closed: no commit, no
        # push — never a vacuous pass that ships blobs the guard never checked.
        public = _public_repo(tmp_path)
        repo = _repo(public)
        repo.bootstrap()
        (repo.captures_dir / "session-x.md").write_text("clean capture\n")
        repo.stage()
        _fail_ls_files(monkeypatch)
        config = ShadowConfig(
            enabled=True,
            remote="git@h:o/r-quarry.git",
            acknowledge_unverified=True,
        )
        sync = CaptureSync(public, config, repo, CaptureReScrubber(repo.captures_dir))
        result = sync.run(fail_open=True)
        assert result.pushed is False
        assert result.committed is False


class TestHasUnpushedCommits:
    def test_local_commit_without_origin_main_is_unpushed(self, tmp_path: Path) -> None:
        # After bootstrap there is no origin/main (never pushed). A local commit
        # must read as UNPUSHED, not "in sync" — the safe direction for a leak.
        public = _public_repo(tmp_path)
        repo = _repo(public)
        repo.bootstrap()
        (repo.captures_dir / "session-a.md").write_text("captured\n")
        repo.stage()
        assert repo.commit() is True
        assert repo.has_unpushed_commits() is True

    def test_no_commits_is_not_unpushed(self, tmp_path: Path) -> None:
        public = _public_repo(tmp_path)
        repo = _repo(public)
        repo.bootstrap()
        # Freshly bootstrapped, no commit yet -> nothing to push.
        assert repo.has_unpushed_commits() is False


class TestRemoteVisibility:
    def _completed(
        self, stdout: str, returncode: int = 0
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="")

    def test_public_detected(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        with patch(
            "quarry.shadow._git.subprocess.run",
            return_value=self._completed('{"visibility": "PUBLIC"}'),
        ):
            assert repo.remote_visibility() is Visibility.PUBLIC

    def test_private_detected(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        with patch(
            "quarry.shadow._git.subprocess.run",
            return_value=self._completed('{"visibility": "private"}'),
        ):
            assert repo.remote_visibility() is Visibility.PRIVATE

    def test_unknown_when_gh_raises(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        with patch(
            "quarry.shadow._git.subprocess.run",
            side_effect=FileNotFoundError("gh not installed"),
        ):
            assert repo.remote_visibility() is Visibility.UNKNOWN

    def test_unknown_when_gh_nonzero(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        with patch(
            "quarry.shadow._git.subprocess.run",
            return_value=self._completed("", returncode=1),
        ):
            assert repo.remote_visibility() is Visibility.UNKNOWN


class TestGitRunnerNeverRaises:
    def test_invalid_utf8_output_returns_failure(self, tmp_path: Path) -> None:
        # text=True decodes stdout as strict UTF-8 inside subprocess.run, so git
        # output with invalid bytes raises UnicodeDecodeError from within the
        # call. GitRunner promises never to raise: it must return (1, "").
        runner = GitRunner(tmp_path)
        decode_error = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        with patch("quarry.shadow._git.subprocess.run", side_effect=decode_error):
            assert runner.run(["git", "log"]) == (1, "")


class TestVisibilityEnum:
    def test_from_gh_mapping(self) -> None:
        assert Visibility.from_gh("PUBLIC") is Visibility.PUBLIC
        assert Visibility.from_gh("private") is Visibility.PRIVATE
        assert Visibility.from_gh("internal") is Visibility.UNKNOWN


class TestGhTarget:
    def test_scp_style_ssh_normalizes(self) -> None:
        # The common punt-labs form; gh rejects this raw and reports UNKNOWN.
        assert ShadowRepo._gh_target("git@github.com:org/repo.git") == (
            "github.com/org/repo"
        )
        assert ShadowRepo._gh_target("git@github.com:org/repo") == (
            "github.com/org/repo"
        )

    def test_ssh_url_normalizes(self) -> None:
        assert ShadowRepo._gh_target("ssh://git@github.com/org/repo.git") == (
            "github.com/org/repo"
        )
        assert ShadowRepo._gh_target("ssh://git@github.com/org/repo") == (
            "github.com/org/repo"
        )

    def test_https_normalizes(self) -> None:
        assert ShadowRepo._gh_target("https://github.com/org/repo.git") == (
            "github.com/org/repo"
        )
        assert ShadowRepo._gh_target("https://github.com/org/repo") == (
            "github.com/org/repo"
        )

    def test_unparseable_passes_through(self) -> None:
        # A URL that does not resolve to host/owner/repo is passed through
        # unchanged: gh returns UNKNOWN, which the gate already refuses/acks.
        assert ShadowRepo._gh_target("not-a-url") == "not-a-url"
        assert ShadowRepo._gh_target("git@github.com:onlyowner") == (
            "git@github.com:onlyowner"
        )

    def test_private_ssh_remote_detected_not_unknown(self, tmp_path: Path) -> None:
        # A private repo behind an scp-style SSH remote must resolve to PRIVATE,
        # not UNKNOWN — the whole point of normalizing before calling gh.
        repo = _repo(tmp_path, remote="git@github.com:org/repo-quarry.git")
        with patch(
            "quarry.shadow._git.subprocess.run",
            return_value=subprocess.CompletedProcess(
                [], 0, stdout='{"visibility": "private"}', stderr=""
            ),
        ):
            assert repo.remote_visibility() is Visibility.PRIVATE

    def test_view_argv_separates_flags_from_target(self, tmp_path: Path) -> None:
        # The normalized target follows a ``--`` separator so a leading-dash
        # host/owner/repo can never be parsed as a gh flag.
        repo = _repo(tmp_path, remote="git@github.com:org/repo-quarry.git")
        with patch(
            "quarry.shadow._git.subprocess.run",
            return_value=subprocess.CompletedProcess(
                [], 0, stdout='{"visibility": "private"}', stderr=""
            ),
        ) as run:
            repo.remote_visibility()
        view_argv = run.call_args_list[0].args[0]
        sep = view_argv.index("--")
        assert view_argv[sep + 1] == "github.com/org/repo-quarry"
        assert view_argv[:sep] == ["gh", "repo", "view", "--json", "visibility"]


class TestCreateRemote:
    def test_unparseable_remote_refuses(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # A remote that does not resolve to owner/repo cannot be auto-created.
        repo = _repo(tmp_path, remote="not-a-url")
        with caplog.at_level("WARNING"):
            assert repo.create_remote() is False
        assert "cannot derive owner/repo" in caplog.text

    def test_scp_remote_creates_host_stripped_owner_repo(self, tmp_path: Path) -> None:
        # scp-style SSH remote -> owner/repo derived (host dropped), created
        # private, then verified private.
        repo = _repo(tmp_path, remote="git@github.com:org/repo-quarry.git")
        create = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        view = subprocess.CompletedProcess(
            [], 0, stdout='{"visibility": "private"}', stderr=""
        )
        with patch(
            "quarry.shadow._git.subprocess.run", side_effect=[create, view]
        ) as run:
            assert repo.create_remote() is True
        create_argv = run.call_args_list[0].args[0]
        # Flags precede a ``--`` separator so a leading-dash owner/repo can never
        # be parsed as a flag (gh/cobra terminate flag parsing at ``--``).
        assert create_argv == [
            "gh",
            "repo",
            "create",
            "--private",
            "--",
            "org/repo-quarry",
        ]

    def test_create_argv_separates_flags_from_dashy_target(
        self, tmp_path: Path
    ) -> None:
        # A derived owner/repo starting with ``-`` must land after ``--`` so gh
        # treats it as the repo name, never a flag.
        repo = _repo(tmp_path, remote="git@github.com:-org/-repo-quarry.git")
        create = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        view = subprocess.CompletedProcess(
            [], 0, stdout='{"visibility": "private"}', stderr=""
        )
        with patch(
            "quarry.shadow._git.subprocess.run", side_effect=[create, view]
        ) as run:
            assert repo.create_remote() is True
        create_argv = run.call_args_list[0].args[0]
        sep = create_argv.index("--")
        assert create_argv[sep + 1] == "-org/-repo-quarry"
        assert all(arg != "-org/-repo-quarry" for arg in create_argv[:sep])
