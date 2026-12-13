"""Behaviour of :class:`quarry.git_walk.GitWalk` against git's own walk."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

from quarry.git_walk import GitWalk

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    import pytest


def _mount_on(mount: Path) -> AbstractContextManager[object]:
    """Patch ``GitWalk._device`` so *mount* reads as another filesystem."""
    device = GitWalk._device

    def device_of(path: Path) -> int | None:
        return 7 if path == mount else device(path)

    return patch.object(GitWalk, "_device", staticmethod(device_of))


def test_a_parent_on_another_filesystem_ends_the_walk(unpinned_root: Path) -> None:
    scratch = unpinned_root / "mount" / "scratch"
    scratch.mkdir(parents=True)
    with _mount_on((unpinned_root / "mount").resolve()):
        assert list(GitWalk(scratch).directories()) == [scratch.resolve()]


def test_across_filesystems_lets_the_walk_cross_a_mount(
    unpinned_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = unpinned_root / "mount" / "scratch"
    scratch.mkdir(parents=True)
    mount = (unpinned_root / "mount").resolve()
    monkeypatch.setenv("GIT_DISCOVERY_ACROSS_FILESYSTEM", "yes")
    with _mount_on(mount):
        walked = list(GitWalk(scratch).directories())
    assert mount in walked


def test_the_walk_without_a_ceiling_ends_at_the_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GIT_CEILING_DIRECTORIES")
    monkeypatch.setenv("GIT_DISCOVERY_ACROSS_FILESYSTEM", "1")
    walked = list(GitWalk(tmp_path).directories())
    assert walked[-1] == Path(walked[-1].anchor)


def test_a_trailing_separator_ceiling_still_stops_the_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = tmp_path / "ceiling" / "scratch"
    start.mkdir(parents=True)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", f"{tmp_path / 'ceiling'}{os.sep}")
    assert list(GitWalk(start).directories()) == [start.resolve()]
