"""Behaviour of :class:`quarry.ethos_tree.EthosTree`, the sidecar locator.

Absence tests build under ``unpinned_root``: ``tmp_path`` sits inside this
repo, whose own vendored ``.punt-labs/ethos/`` an ancestor walk would find.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from quarry.ethos_tree import EthosTree
from tests.hermetic_env import ENV
from tests.inert_git import INERT_KINDS, plant_inert_git, plant_repository

if TYPE_CHECKING:
    from collections.abc import Iterator


def _vendor_identity(root: Path, handle: str) -> Path:
    """Deposit ``<root>/.punt-labs/ethos/identities/<handle>.yaml``; return the dir."""
    identities = root / ".punt-labs" / "ethos" / "identities"
    identities.mkdir(parents=True, exist_ok=True)
    (identities / f"{handle}.yaml").write_text(f"name: {handle}\n")
    return identities


@pytest.fixture
def global_identity() -> Iterator[Path]:
    """Deposit ``kpz.yaml`` in the (redirected) global tree for one test."""
    home = EthosTree.global_identities()
    home.mkdir(parents=True, exist_ok=True)
    identity = home / "kpz.yaml"
    identity.write_text("name: kpz\n")
    yield identity
    identity.unlink(missing_ok=True)


class TestAncestors:
    def test_starts_at_cwd_and_ends_at_root(self, tmp_path: Path) -> None:
        deep = tmp_path / "a" / "b"
        deep.mkdir(parents=True)
        chain = list(EthosTree(deep).ancestors())
        assert chain[0] == deep.resolve()
        assert chain[-1] == Path(chain[-1].anchor)
        assert tmp_path.resolve() in chain

    def test_accepts_a_string_cwd(self, tmp_path: Path) -> None:
        assert next(EthosTree(str(tmp_path)).ancestors()) == tmp_path.resolve()


class TestRepoAncestors:
    """The bounded walk both the pin lookup and the sidecar lookup share."""

    def test_ends_at_the_checkout_root_inclusive(self, unpinned_root: Path) -> None:
        child = unpinned_root / "child"
        deep = child / "src" / "pkg"
        deep.mkdir(parents=True)
        plant_repository(child)
        assert list(EthosTree(deep).repo_roots()) == [child.resolve()]

    def test_the_override_names_the_root_without_a_git_entry(
        self, unpinned_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ethos reads the pin at ``ETHOS_REPO_ROOT`` whatever git says of the cwd."""
        override = unpinned_root / "override"
        (override / ".punt-labs" / "ethos").mkdir(parents=True)
        elsewhere = unpinned_root / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.setenv("ETHOS_REPO_ROOT", str(override))
        assert list(EthosTree(elsewhere).repo_roots()) == [override.resolve()]

    def test_an_override_without_an_ethos_store_refuses_the_walk(
        self, unpinned_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ethos refuses the override, so a leftover pin there must not be read."""
        override = unpinned_root / "override"
        (override / ".punt-labs").mkdir(parents=True)
        monkeypatch.setenv("ETHOS_REPO_ROOT", str(override))
        assert list(EthosTree(override).repo_roots()) == []

    def test_a_nested_git_that_git_skips_is_still_the_root(
        self, unpinned_root: Path
    ) -> None:
        """Git reports the enclosing checkout for a skipped ``.git``; ethos does not."""
        outer = unpinned_root / "outer"
        outer.mkdir()
        subprocess.run(["git", "init", "-q", str(outer)], check=True)
        child = outer / "child"
        plant_repository(child)
        (child / ".git" / "HEAD").write_text("garbage\n")
        assert list(EthosTree(child).repo_roots()) == [child.resolve()]

    def test_a_core_worktree_that_does_not_contain_the_directory_is_ignored(
        self, unpinned_root: Path
    ) -> None:
        inner = unpinned_root / "inner"
        other = unpinned_root / "other"
        inner.mkdir()
        other.mkdir()
        subprocess.run(["git", "init", "-q", str(inner)], check=True)
        subprocess.run(
            ["git", "-C", str(inner), "config", "core.worktree", str(other)],
            check=True,
        )
        assert list(EthosTree(inner).repo_roots()) == [inner.resolve()]

    def test_a_session_inside_core_worktree_resolves_to_that_work_tree(
        self, unpinned_root: Path
    ) -> None:
        """Ethos asks git from the session directory; the root is the work tree."""
        repo = unpinned_root / "repo"
        work = repo / "work"
        work.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "config", "core.worktree", str(work)],
            check=True,
        )
        assert list(EthosTree(work).repo_roots()) == [work.resolve()]

    def test_a_top_level_with_a_unicode_line_separator_is_kept_exactly(
        self, unpinned_root: Path
    ) -> None:
        top = unpinned_root / f"top{chr(0x2028)}name"
        inner = top / "inner"
        inner.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(inner)], check=True)
        subprocess.run(
            ["git", "-C", str(inner), "config", "core.worktree", "../.."], check=True
        )
        assert list(EthosTree(inner).repo_roots()) == [top.resolve()]

    def test_an_override_whose_store_cannot_be_searched_refuses_the_walk(
        self, unpinned_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        override = unpinned_root / "override"
        sealed = override / ".punt-labs"
        sealed.mkdir(parents=True)
        sealed.chmod(0o000)
        monkeypatch.setenv("ETHOS_REPO_ROOT", str(override))
        try:
            assert list(EthosTree(override).repo_roots()) == []
        finally:
            sealed.chmod(0o700)

    def test_a_top_level_ending_in_a_space_is_kept_exactly(
        self, unpinned_root: Path
    ) -> None:
        top = unpinned_root / "top "
        inner = top / "inner"
        inner.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(inner)], check=True)
        subprocess.run(
            ["git", "-C", str(inner), "config", "core.worktree", "../.."], check=True
        )
        assert list(EthosTree(inner).repo_roots()) == [top.resolve()]

    def test_an_override_that_is_not_a_directory_refuses_the_walk(
        self, unpinned_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        child = unpinned_root / "child"
        plant_repository(child)
        monkeypatch.setenv("ETHOS_REPO_ROOT", str(unpinned_root / "missing"))
        assert list(EthosTree(child).repo_roots()) == []

    def test_the_root_is_the_top_level_git_reports_for_core_worktree(
        self, unpinned_root: Path
    ) -> None:
        """``core.worktree`` can place the work tree above the ``.git`` directory."""
        top = unpinned_root / "top"
        inner = top / "inner"
        inner.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(inner)], check=True)
        subprocess.run(
            ["git", "-C", str(inner), "config", "core.worktree", "../.."], check=True
        )
        assert list(EthosTree(inner).repo_roots()) == [top.resolve()]

    @pytest.mark.parametrize("kind", INERT_KINDS)
    def test_an_inert_git_entry_refuses_the_walk(
        self, unpinned_root: Path, kind: str
    ) -> None:
        """Ethos refuses an unaccepted ``.git``, not adopting the checkout above."""
        child = unpinned_root / "child"
        child.mkdir()
        plant_inert_git(child, kind)
        assert list(EthosTree(child).repo_roots()) == []

    def test_a_git_directory_holding_only_head_refuses_the_walk(
        self, unpinned_root: Path
    ) -> None:
        """``usableGitDir`` also wants ``objects/`` and ``refs/``."""
        child = unpinned_root / "child"
        (child / ".git").mkdir(parents=True)
        (child / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        assert list(EthosTree(child).repo_roots()) == []

    def test_a_git_directory_with_no_head_refuses_the_walk(
        self, unpinned_root: Path
    ) -> None:
        child = unpinned_root / "child"
        (child / ".git").mkdir(parents=True)
        (child / ".git" / "junk").write_text("x")
        assert list(EthosTree(child).repo_roots()) == []

    def test_a_head_that_is_a_directory_refuses_the_walk(
        self, unpinned_root: Path
    ) -> None:
        child = unpinned_root / "child"
        plant_repository(child)
        (child / ".git" / "HEAD").unlink()
        (child / ".git" / "HEAD").mkdir()
        assert list(EthosTree(child).repo_roots()) == []

    def test_a_head_symlink_into_refs_is_a_repository_even_when_unborn(
        self, unpinned_root: Path
    ) -> None:
        child = unpinned_root / "child"
        plant_repository(child)
        (child / ".git" / "HEAD").unlink()
        (child / ".git" / "HEAD").symlink_to("refs/heads/unborn")
        assert list(EthosTree(child).repo_roots()) == [child.resolve()]

    def test_a_head_symlink_elsewhere_refuses_the_walk(
        self, unpinned_root: Path
    ) -> None:
        child = unpinned_root / "child"
        plant_repository(child)
        (child / ".git" / "HEAD").unlink()
        (child / ".git" / "HEAD").symlink_to("../elsewhere")
        assert list(EthosTree(child).repo_roots()) == []

    @pytest.mark.parametrize(
        "content", ["", "garbage\n", "gitdir: /does/not/exist\n", "gitdir:\n"]
    )
    def test_stops_at_a_git_file_git_cannot_follow(
        self, unpinned_root: Path, content: str
    ) -> None:
        """Git dies on a malformed or dangling gitfile instead of looking upward."""
        child = unpinned_root / "child"
        child.mkdir()
        (child / ".git").write_text(content)
        assert list(EthosTree(child).repo_roots()) == []

    def test_a_git_file_naming_a_directory_without_objects_stops_the_walk(
        self, unpinned_root: Path
    ) -> None:
        gitdir = unpinned_root / "elsewhere"
        gitdir.mkdir()
        (gitdir / "HEAD").write_text("ref: refs/heads/main\n")
        worktree = unpinned_root / "wt"
        worktree.mkdir()
        (worktree / ".git").write_text(f"gitdir: {gitdir}\n")
        assert list(EthosTree(worktree).repo_roots()) == []

    def test_a_git_file_naming_a_directory_is_a_root(self, unpinned_root: Path) -> None:
        gitdir = unpinned_root / "elsewhere"
        plant_repository(gitdir.parent / "holder")
        (gitdir).mkdir()
        (gitdir / "HEAD").write_text("ref: refs/heads/main\n")
        (gitdir / "objects").mkdir()
        (gitdir / "refs").mkdir()
        worktree = unpinned_root / "wt"
        worktree.mkdir()
        (worktree / ".git").write_text(f"gitdir: {gitdir}\n")
        assert list(EthosTree(worktree).repo_roots()) == [worktree.resolve()]

    def test_a_linked_worktree_gitdir_uses_its_commondir(
        self, unpinned_root: Path
    ) -> None:
        main = unpinned_root / "main"
        plant_repository(main)
        linked = main / ".git" / "worktrees" / "wt"
        linked.mkdir(parents=True)
        (linked / "HEAD").write_text("ref: refs/heads/wt\n")
        (linked / "commondir").write_text("../..\n")
        worktree = unpinned_root / "wt"
        worktree.mkdir()
        (worktree / ".git").write_text(f"gitdir: {linked}\n")
        assert list(EthosTree(worktree).repo_roots()) == [worktree.resolve()]

    @pytest.mark.parametrize("target", [".git", "missing"])
    def test_a_dead_git_symlink_refuses_the_walk(
        self, unpinned_root: Path, target: str
    ) -> None:
        child = unpinned_root / "child"
        deep = child / "src"
        deep.mkdir(parents=True)
        (child / ".git").symlink_to(target)
        assert list(EthosTree(deep).repo_roots()) == []

    def test_a_home_that_is_a_checkout_is_the_repo_root(
        self, unpinned_root: Path
    ) -> None:
        """A dotfiles checkout: ethos reads ``<home>/.punt-labs/ethos.yaml``."""
        home = unpinned_root / "home"
        notes = home / "notes"
        notes.mkdir(parents=True)
        plant_repository(home)
        assert list(EthosTree(notes).repo_roots()) == [home.resolve()]

    def test_a_home_that_is_not_a_checkout_holds_no_pin(
        self, unpinned_root: Path
    ) -> None:
        """Ethos reads the repo pin only at a git root (``gitLocate``)."""
        home = unpinned_root / "home"
        notes = home / "notes"
        notes.mkdir(parents=True)
        (home / ".punt-labs").mkdir()
        (home / ".punt-labs" / "ethos.yaml").write_text("agent: claude\n")
        assert home / ".punt-labs" / "ethos.yaml" not in list(
            EthosTree(notes).pin_files()
        )

    def test_a_home_inside_a_checkout_does_not_end_the_walk(
        self, unpinned_root: Path
    ) -> None:
        """Ethos resolves the pin at the checkout root above a redirected home."""
        home = unpinned_root / "home"
        scratch = home / "scratch"
        scratch.mkdir(parents=True)
        assert list(EthosTree(scratch).repo_roots()) == [unpinned_root.resolve()]

    def test_a_ceiling_directory_ends_the_walk_before_it(
        self, unpinned_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Git never examines a ceiling directory or anything above it."""
        ceiling = unpinned_root / "ceiling"
        scratch = ceiling / "scratch"
        scratch.mkdir(parents=True)
        plant_repository(unpinned_root / "outer")
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(ceiling))
        assert list(EthosTree(scratch).repo_roots()) == []

    def test_a_ceiling_equal_to_the_start_does_not_hide_the_start(
        self, unpinned_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Git applies a ceiling only to proper ancestors (``ceilingOffset``)."""
        repo = unpinned_root / "a"
        repo.mkdir()
        plant_repository(repo)
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(repo))
        assert list(EthosTree(repo).repo_roots()) == [repo.resolve()]

    def test_the_longest_ancestor_ceiling_wins(
        self, unpinned_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        outer = unpinned_root / "outer"
        inner = outer / "inner"
        start = inner / "start"
        start.mkdir(parents=True)
        ceilings = os.pathsep.join([str(outer), str(inner)])
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", ceilings)
        assert list(EthosTree(start).repo_roots()) == []

    def test_a_relative_ceiling_is_ignored(
        self, unpinned_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``gitCeilings`` drops a relative entry, whatever the working directory."""
        ceiling = unpinned_root / "ceiling"
        scratch = ceiling / "scratch"
        scratch.mkdir(parents=True)
        monkeypatch.chdir(ceiling)
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", ".")
        assert list(EthosTree(scratch).repo_roots()) == [unpinned_root.resolve()]

    def test_an_entry_after_an_empty_one_is_not_resolved(
        self, unpinned_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Git keeps such an entry as written, so a symlink names nothing it walks."""
        real = unpinned_root / "real"
        scratch = real / "scratch"
        scratch.mkdir(parents=True)
        link = unpinned_root / "link"
        link.symlink_to(real)
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", f"{os.pathsep}{link}")
        assert list(EthosTree(scratch).repo_roots()) == [unpinned_root.resolve()]

    def test_a_session_under_the_test_home_never_reaches_the_real_home(
        self, tmp_path: Path
    ) -> None:
        """The suite's own ceiling keeps every walk below the redirected home."""
        walked = list(EthosTree(tmp_path).repo_roots())
        assert all(ancestor.is_relative_to(ENV.home.resolve()) for ancestor in walked)
        assert ENV.home.resolve() not in walked


class TestUnacceptedGitRefusal:
    """A present ``.git`` ethos does not accept hides the enclosing checkout.

    ``gitLocate`` runs ``walkedPast``, whose ``unacceptedDotGit`` refuses on any
    existing ``.git`` below the root; ethos then answers from neither the
    enclosing repository nor the global store.
    """

    @staticmethod
    def _pinned_parent_with_child(root: Path) -> Path:
        plant_repository(root)
        _vendor_identity(root, "outer")
        (root / ".punt-labs" / "ethos.yaml").write_text("agent: outer\n")
        child = root / "child"
        child.mkdir()
        return child

    def _assert_refused(self, child: Path) -> None:
        tree = EthosTree(child)
        assert list(tree.pin_files()) == []
        assert tree.nearest(Path(".punt-labs") / "ethos" / "identities") is None

    def test_an_empty_git_directory_hides_the_enclosing_pin(
        self, unpinned_root: Path
    ) -> None:
        child = self._pinned_parent_with_child(unpinned_root)
        (child / ".git").mkdir()
        self._assert_refused(child)

    def test_a_dangling_git_symlink_hides_the_enclosing_pin(
        self, unpinned_root: Path
    ) -> None:
        child = self._pinned_parent_with_child(unpinned_root)
        (child / ".git").symlink_to("missing")
        self._assert_refused(child)

    def test_a_git_directory_without_objects_hides_the_enclosing_pin(
        self, unpinned_root: Path
    ) -> None:
        child = self._pinned_parent_with_child(unpinned_root)
        (child / ".git").mkdir()
        (child / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        self._assert_refused(child)

    def test_an_unaccepted_entry_is_refused(self, unpinned_root: Path) -> None:
        child = self._pinned_parent_with_child(unpinned_root)
        (child / ".git").mkdir()
        assert EthosTree(child).is_refused() is True

    def test_a_checkout_is_not_refused(self, unpinned_root: Path) -> None:
        plant_repository(unpinned_root)
        assert EthosTree(unpinned_root).is_refused() is False

    def test_no_checkout_is_not_refused(self, unpinned_root: Path) -> None:
        assert EthosTree(unpinned_root).is_refused() is False

    def test_a_refused_entry_reads_no_global_identity(
        self, unpinned_root: Path, global_identity: Path
    ) -> None:
        child = self._pinned_parent_with_child(unpinned_root)
        (child / ".git").mkdir()
        assert global_identity.is_file()
        assert EthosTree(child).identity_exists("kpz") is False

    def test_a_refused_entry_below_the_start_hides_the_enclosing_pin(
        self, unpinned_root: Path
    ) -> None:
        child = self._pinned_parent_with_child(unpinned_root)
        (child / ".git").mkdir()
        deep = child / "src" / "pkg"
        deep.mkdir(parents=True)
        self._assert_refused(deep)


class TestPinFiles:
    def test_new_file_precedes_legacy_at_the_root(self, tmp_path: Path) -> None:
        plant_repository(tmp_path)
        first, second, *_ = EthosTree(tmp_path).pin_files()
        assert first == tmp_path.resolve() / ".punt-labs" / "ethos.yaml"
        assert second == tmp_path.resolve() / ".punt-labs" / "ethos" / "config.yaml"

    def test_candidates_are_not_checked_for_existence(self, tmp_path: Path) -> None:
        plant_repository(tmp_path)
        assert not any(
            pin.exists() for pin in list(EthosTree(tmp_path).pin_files())[:2]
        )

    def test_candidates_stop_at_the_checkout_root(self, unpinned_root: Path) -> None:
        """A parent directory's pin is never a candidate for a repo's session.

        Attribution reads the pin of the checkout a session is opened in; the
        walk that finds it is bounded exactly like the vendored-tree walk, so a
        workspace meta-repo's pin cannot name the identity of a child repo.
        """
        child = unpinned_root / "child"
        plant_repository(child)
        candidates = list(EthosTree(child / "src").pin_files())
        assert candidates
        assert all(pin.is_relative_to(child.resolve()) for pin in candidates)


class TestNearest:
    def test_finds_the_vendored_tree_from_a_subdirectory(self, tmp_path: Path) -> None:
        plant_repository(tmp_path)
        identities = _vendor_identity(tmp_path, "rmh")
        deep = tmp_path / "src" / "quarry"
        deep.mkdir(parents=True)
        assert EthosTree(deep).vendored_identities() == identities.resolve()

    def test_only_the_checkout_roots_tree_is_used(self, tmp_path: Path) -> None:
        plant_repository(tmp_path)
        outer = _vendor_identity(tmp_path, "outer")
        inner = tmp_path / "inner"
        _vendor_identity(inner, "inner")
        assert EthosTree(inner).vendored_identities() == outer.resolve()

    def test_no_repository_means_no_vendored_tree(self, tmp_path: Path) -> None:
        """Outside a git repository ethos answers from the global store only."""
        _vendor_identity(tmp_path, "rmh")
        assert EthosTree(tmp_path).vendored_identities() is None

    def test_none_when_absent(self, unpinned_root: Path) -> None:
        assert EthosTree(unpinned_root).vendored_identities() is None
        assert EthosTree(unpinned_root).missions_dir() is None

    def test_a_file_at_the_path_is_not_a_tree(self, unpinned_root: Path) -> None:
        ethos = unpinned_root / ".punt-labs" / "ethos"
        ethos.mkdir(parents=True)
        (ethos / "missions").write_text("not a directory")
        assert EthosTree(unpinned_root).missions_dir() is None

    def test_missions_dir_found_from_a_subdirectory(self, unpinned_root: Path) -> None:
        missions = unpinned_root / ".punt-labs" / "ethos" / "missions"
        missions.mkdir(parents=True)
        sub = unpinned_root / "src"
        sub.mkdir()
        assert EthosTree(sub).missions_dir() == missions.resolve()

    def test_search_stops_at_the_enclosing_git_root(self, unpinned_root: Path) -> None:
        """A vendored tree belongs to the repo that contains cwd, not a parent repo.

        Ethos reads the git root only; stopping there keeps ``quarry enable``
        from refreshing (and diffing) a workspace meta-repo's vendored tree
        when run inside one of its child repositories.
        """
        _vendor_identity(unpinned_root, "outer")
        child = unpinned_root / "child"
        plant_repository(child)
        assert EthosTree(child / "src").vendored_identities() is None
        assert EthosTree(child).identity_exists("outer") is False

    def test_git_root_itself_is_searched(self, unpinned_root: Path) -> None:
        identities = _vendor_identity(unpinned_root, "rmh")
        assert EthosTree(unpinned_root).vendored_identities() == identities.resolve()

    def test_worktree_git_file_is_a_repo_boundary(self, unpinned_root: Path) -> None:
        _vendor_identity(unpinned_root, "outer")
        worktree = unpinned_root / "wt"
        worktree.mkdir()
        gitdir = unpinned_root / "elsewhere"
        gitdir.mkdir()
        (worktree / ".git").write_text(f"gitdir: {gitdir}\n")
        assert EthosTree(worktree).vendored_identities() is None


class TestIdentitiesDirs:
    def test_vendored_then_global_when_both_present(self, tmp_path: Path) -> None:
        plant_repository(tmp_path)
        vendored = _vendor_identity(tmp_path, "rmh")
        home = EthosTree.global_identities()
        home.mkdir(parents=True, exist_ok=True)
        assert EthosTree(tmp_path).identities_dirs() == (vendored.resolve(), home)

    def test_only_present_trees_are_returned(self, tmp_path: Path) -> None:
        """A missing global tree is omitted, not returned as a dangling path."""
        plant_repository(tmp_path)
        vendored = _vendor_identity(tmp_path, "rmh")
        dirs = EthosTree(tmp_path).identities_dirs()
        assert dirs[0] == vendored.resolve()
        assert all(path.is_dir() for path in dirs)

    def test_global_identities_reads_home_at_call_time(self) -> None:
        assert EthosTree.global_identities() == (
            Path.home() / ".punt-labs" / "ethos" / "identities"
        )


class TestIdentityExists:
    def test_vendored_identity(self, unpinned_root: Path) -> None:
        _vendor_identity(unpinned_root, "rmh")
        assert EthosTree(unpinned_root).identity_exists("rmh") is True

    def test_unknown_handle(self, unpinned_root: Path) -> None:
        _vendor_identity(unpinned_root, "rmh")
        assert EthosTree(unpinned_root).identity_exists("general-purpose") is False

    @pytest.mark.usefixtures("global_identity")
    def test_global_identity(self, unpinned_root: Path) -> None:
        assert EthosTree(unpinned_root).identity_exists("kpz") is True

    @pytest.mark.parametrize("handle", ["../claude", "", "A B", "Claude", "a/b"])
    def test_invalid_handles_never_probe_the_filesystem(
        self, unpinned_root: Path, handle: str
    ) -> None:
        """A traversal, blank, or uppercase handle is rejected before any path."""
        _vendor_identity(unpinned_root, "claude")
        assert EthosTree.is_valid_handle(handle) is False
        assert EthosTree(unpinned_root).identity_exists(handle) is False

    def test_directory_named_like_an_identity_does_not_count(
        self, unpinned_root: Path
    ) -> None:
        identities = _vendor_identity(unpinned_root, "rmh")
        (identities / "ghost.yaml").mkdir()
        assert EthosTree(unpinned_root).identity_exists("ghost") is False

    def test_symlinked_vendored_identity_is_not_an_identity(
        self, unpinned_root: Path, tmp_path: Path
    ) -> None:
        """A committed link to a file outside the checkout registers nothing.

        Otherwise SubagentStop would file ``memory-<handle>`` for a handle the
        repo never vendored — attribution decided by wherever the link points.
        """
        outside = tmp_path / "outside-rmh.yaml"
        outside.write_text("name: rmh\n")
        identities = _vendor_identity(unpinned_root, "claude")
        (identities / "rmh.yaml").symlink_to(outside)
        assert (identities / "rmh.yaml").is_file()  # what a naive probe says
        assert EthosTree(unpinned_root).identity_exists("rmh") is False
        assert EthosTree(unpinned_root).identity_exists("claude") is True

    def test_symlinked_vendored_identities_directory_is_not_a_tree(
        self, unpinned_root: Path, tmp_path: Path
    ) -> None:
        other = tmp_path / "other"
        _vendor_identity(other, "rmh")
        ethos = unpinned_root / ".punt-labs" / "ethos"
        ethos.mkdir(parents=True)
        (ethos / "identities").symlink_to(other / ".punt-labs" / "ethos" / "identities")
        assert EthosTree(unpinned_root).identity_exists("rmh") is False

    def test_symlinked_global_identity_is_honoured(
        self, unpinned_root: Path, tmp_path: Path
    ) -> None:
        """The global tree is the operator's: a dotfile-manager link counts."""
        outside = tmp_path / "dotfiles-kpz.yaml"
        outside.write_text("name: kpz\n")
        home = EthosTree.global_identities()
        home.mkdir(parents=True, exist_ok=True)
        link = home / "kpz.yaml"
        link.symlink_to(outside)
        try:
            assert EthosTree(unpinned_root).identity_exists("kpz") is True
        finally:
            link.unlink()


class TestCheckoutRoot:
    def test_strips_the_sidecar_layout(self, tmp_path: Path) -> None:
        sidecar = tmp_path / "repo" / ".punt-labs" / "ethos" / "missions"
        assert EthosTree.checkout_root(sidecar) == tmp_path / "repo"

    def test_pin_files_root_at_their_ancestor(self, tmp_path: Path) -> None:
        """Both pin shapes seal at the directory that holds ``.punt-labs``."""
        repo = tmp_path / "repo"
        assert EthosTree.checkout_root(repo / ".punt-labs" / "ethos.yaml") == repo
        assert (
            EthosTree.checkout_root(repo / ".punt-labs" / "ethos" / "config.yaml")
            == repo
        )

    def test_a_file_deep_in_the_sidecar_roots_at_the_checkout(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        deep = repo / ".punt-labs" / "ethos" / "identities" / "rmh.yaml"
        assert EthosTree.checkout_root(deep) == repo

    def test_a_path_outside_any_sidecar_is_a_bug(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match=r"\.punt-labs"):
            EthosTree.checkout_root(tmp_path / "repo" / "src" / "x.py")

    def test_agrees_with_the_locator(self, unpinned_root: Path) -> None:
        identities = _vendor_identity(unpinned_root, "rmh")
        located = EthosTree(unpinned_root / "src").vendored_identities()
        assert located == identities
        assert EthosTree.checkout_root(identities) == unpinned_root
