"""Plant ``.git`` entries that hold nothing git could open, for marker tests."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from pathlib import Path

INERT_KINDS: Final = ("fifo", "empty_dir")


def plant_inert_git(directory: Path, kind: str) -> None:
    """Create ``directory/.git`` as a FIFO or an empty directory."""
    marker = directory / ".git"
    if kind == "fifo":
        os.mkfifo(marker)
    elif kind == "empty_dir":
        marker.mkdir()
    else:
        msg = f"unknown inert .git kind: {kind!r}"
        raise ValueError(msg)


def plant_repository(directory: Path) -> None:
    """Create ``directory/.git`` as a directory that holds a ``HEAD``."""
    (directory / ".git").mkdir(parents=True, exist_ok=True)
    (directory / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
