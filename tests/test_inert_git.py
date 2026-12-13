"""The helper that plants inert ``.git`` entries names the kinds it can plant."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.inert_git import INERT_KINDS, plant_inert_git

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize("kind", INERT_KINDS)
def test_every_listed_kind_plants_an_entry(tmp_path: Path, kind: str) -> None:
    plant_inert_git(tmp_path, kind)
    assert (tmp_path / ".git").lstat()


def test_an_unknown_kind_is_refused_not_planted_as_a_directory(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match=r"unknown inert \.git kind"):
        plant_inert_git(tmp_path, "fifo-ish")
    assert not (tmp_path / ".git").exists()
