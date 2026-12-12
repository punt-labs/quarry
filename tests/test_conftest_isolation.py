"""The suite's own isolation: where test projects live and what may reach above them."""

from __future__ import annotations

import os
import tempfile
from typing import TYPE_CHECKING

import pytest

from tests import conftest
from tests.hermetic_env import ENV
from tests.inert_git import plant_repository, scratch_repository

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def temp_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the suite's temp base at a directory under test, restoring it after."""
    base = tmp_path / "base"
    monkeypatch.setattr(conftest, "_pytest_tmp_base", lambda: base)
    monkeypatch.setattr(tempfile, "tempdir", tempfile.tempdir)
    return base


def test_a_temp_base_inside_a_repository_is_refused(
    temp_base: Path, tmp_path: Path, pytestconfig: pytest.Config
) -> None:
    plant_repository(tmp_path)
    with pytest.raises(pytest.UsageError, match="inside a repository"):
        conftest.pytest_configure(pytestconfig)


def test_a_temp_base_that_reaches_an_ethos_pin_is_refused(
    temp_base: Path, tmp_path: Path, pytestconfig: pytest.Config
) -> None:
    (tmp_path / ".punt-labs").mkdir()
    (tmp_path / ".punt-labs" / "ethos.yaml").write_text("agent: claude\n")
    with pytest.raises(pytest.UsageError, match="ethos tree"):
        conftest.pytest_configure(pytestconfig)


def test_a_temp_base_that_reaches_vendored_identities_is_refused(
    temp_base: Path, tmp_path: Path, pytestconfig: pytest.Config
) -> None:
    (tmp_path / ".punt-labs" / "ethos" / "identities").mkdir(parents=True)
    with pytest.raises(pytest.UsageError, match="ethos tree"):
        conftest.pytest_configure(pytestconfig)


def test_an_isolated_temp_base_becomes_the_temp_directory(
    temp_base: Path, pytestconfig: pytest.Config
) -> None:
    conftest.pytest_configure(pytestconfig)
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
