"""Behaviour of :class:`quarry.git_marker.GitMarker`, the one repository predicate."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from quarry.git_marker import GitMarker
from tests.inert_git import INERT_KINDS, plant_inert_git, plant_repository

if TYPE_CHECKING:
    from pathlib import Path


def test_a_directory_with_contents_is_a_repository(tmp_path: Path) -> None:
    plant_repository(tmp_path)
    assert GitMarker(tmp_path).is_repository()


def test_a_regular_file_is_a_repository_even_when_unparseable(tmp_path: Path) -> None:
    (tmp_path / ".git").write_bytes(b"")
    assert GitMarker(tmp_path).is_repository()


def test_a_missing_entry_is_not_a_repository(tmp_path: Path) -> None:
    assert not GitMarker(tmp_path).is_repository()


@pytest.mark.parametrize("kind", INERT_KINDS)
def test_an_inert_entry_is_not_a_repository(tmp_path: Path, kind: str) -> None:
    plant_inert_git(tmp_path, kind)
    assert not GitMarker(tmp_path).is_repository()


def test_a_symlink_to_nothing_is_a_repository(tmp_path: Path) -> None:
    """A pointer git cannot follow is skipped by git, so it must stop the walk."""
    (tmp_path / ".git").symlink_to(tmp_path / "gone")
    assert GitMarker(tmp_path).is_repository()


def test_a_symlink_loop_is_a_repository(tmp_path: Path) -> None:
    (tmp_path / ".git").symlink_to(".git")
    assert GitMarker(tmp_path).is_repository()


def test_a_symlink_to_a_repository_is_a_repository(tmp_path: Path) -> None:
    plant_repository(tmp_path / "real")
    (tmp_path / ".git").symlink_to(tmp_path / "real" / ".git")
    assert GitMarker(tmp_path).is_repository()


def test_a_symlink_to_a_fifo_is_not_a_repository(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "pipe")
    (tmp_path / ".git").symlink_to(tmp_path / "pipe")
    assert not GitMarker(tmp_path).is_repository()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can stat through any directory")
def test_a_symlink_into_an_unsearchable_directory_is_a_repository_not_an_error(
    tmp_path: Path,
) -> None:
    """EACCES while following the link is an undecidable marker, never a raise."""
    sealed = tmp_path / "sealed"
    (sealed / "inner").mkdir(parents=True)
    (tmp_path / ".git").symlink_to(sealed / "inner")
    sealed.chmod(0)
    try:
        assert GitMarker(tmp_path).is_repository()
    finally:
        sealed.chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list any directory")
def test_an_unlistable_directory_fails_closed(tmp_path: Path) -> None:
    plant_repository(tmp_path)
    (tmp_path / ".git").chmod(0)
    try:
        assert GitMarker(tmp_path).is_repository()
    finally:
        (tmp_path / ".git").chmod(0o755)


def test_nearest_skips_inert_entries(tmp_path: Path) -> None:
    plant_repository(tmp_path)
    inner = tmp_path / "inner"
    inner.mkdir()
    os.mkfifo(inner / ".git")
    found = GitMarker.nearest(inner, include_parents=True)
    assert found is not None
    assert found.directory == tmp_path


def test_nearest_without_parents_looks_only_at_start(tmp_path: Path) -> None:
    plant_repository(tmp_path)
    inner = tmp_path / "inner"
    inner.mkdir()
    assert GitMarker.nearest(inner, include_parents=False) is None


def test_checkout_roots_end_at_the_first_repository(tmp_path: Path) -> None:
    plant_repository(tmp_path)
    inner = tmp_path / "a" / "b"
    inner.mkdir(parents=True)
    os.mkfifo(tmp_path / "a" / ".git")
    assert list(GitMarker.checkout_roots(inner)) == [inner, tmp_path / "a", tmp_path]
