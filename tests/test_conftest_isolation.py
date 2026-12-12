"""The suite's own isolation: where test projects live and what may reach above them."""

from __future__ import annotations

import os
import tempfile
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from tests import conftest
from tests.hermetic_env import ENV
from tests.inert_git import plant_repository, scratch_repository

if TYPE_CHECKING:
    from pathlib import Path


def _config(basetemp: Path | None) -> pytest.Config:
    """Return a config whose ``--basetemp`` option is exactly *basetemp*.

    The live ``pytestconfig`` carries whatever the caller passed on the command
    line, so a test of the default base must not borrow it.
    """
    option = SimpleNamespace(basetemp=None if basetemp is None else str(basetemp))
    return cast("pytest.Config", SimpleNamespace(option=option))


@pytest.fixture
def temp_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the suite's temp base at a directory under test, restoring it after."""
    base = tmp_path / "base"
    monkeypatch.setattr(conftest, "_pytest_tmp_base", lambda: base)
    monkeypatch.setattr(tempfile, "tempdir", tempfile.tempdir)
    return base


def test_a_temp_base_inside_a_repository_is_refused(
    temp_base: Path, tmp_path: Path
) -> None:
    plant_repository(tmp_path)
    with pytest.raises(pytest.UsageError, match="inside a repository"):
        conftest.pytest_configure(_config(None))


def test_an_explicit_basetemp_inside_a_repository_is_refused(tmp_path: Path) -> None:
    plant_repository(tmp_path)
    with pytest.raises(pytest.UsageError, match="inside a repository"):
        conftest.pytest_configure(_config(tmp_path / "work"))


def test_an_explicit_basetemp_is_not_the_default_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default base is not what pytest uses, so it must not be the one tested."""
    default = tmp_path / "default"
    monkeypatch.setattr(conftest, "_pytest_tmp_base", lambda: default)
    plant_repository(default)
    monkeypatch.setattr(tempfile, "tempdir", tempfile.tempdir)
    conftest.pytest_configure(_config(tmp_path / "work"))
    assert tempfile.tempdir != str(default)


def test_an_isolated_temp_base_becomes_the_temp_directory(temp_base: Path) -> None:
    conftest.pytest_configure(_config(None))
    assert tempfile.tempdir == str(temp_base)


def test_the_real_temp_base_sits_below_the_redirected_home() -> None:
    """Its ancestors up to the session home are the only ones a walk can read."""
    base = conftest._pytest_tmp_base()
    assert base.is_relative_to(ENV.home)


def _leave_an_unremovable_entry(parent: Path) -> None:
    with scratch_repository(parent) as root:
        sealed = root / "sealed"
        (sealed / "inner").mkdir(parents=True)
        sealed.chmod(0)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can remove any directory")
def test_a_fixture_that_leaves_an_unremovable_entry_is_reported(
    tmp_path: Path,
) -> None:
    """Teardown must say so when a test left something it cannot delete."""
    try:
        with pytest.raises(PermissionError):
            _leave_an_unremovable_entry(tmp_path)
    finally:
        for sealed in tmp_path.glob("unpinned-*/sealed"):
            sealed.chmod(0o755)
