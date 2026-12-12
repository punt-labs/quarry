"""Plant ``.git`` entries that hold nothing git could open, for marker tests."""

from __future__ import annotations

import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Generator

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
    """Create ``directory/.git`` holding ``HEAD``, ``objects/`` and ``refs/``."""
    dot = directory / ".git"
    (dot / "objects").mkdir(parents=True, exist_ok=True)
    (dot / "refs").mkdir(parents=True, exist_ok=True)
    (dot / "HEAD").write_text("ref: refs/heads/main\n")


@contextmanager
def scratch_repository(parent: Path) -> Generator[Path]:
    """Yield a repository root under *parent*, removed on exit.

    Removal reports what it cannot delete: a test that leaves an entry it made
    unreadable has leaked a fixture, and hiding that hides the leak.
    """
    root = Path(tempfile.mkdtemp(prefix="unpinned-", dir=parent))
    plant_repository(root)
    yield root
    shutil.rmtree(root)
