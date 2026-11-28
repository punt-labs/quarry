"""Run read-only Git queries for checkout-local activation paths."""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import TYPE_CHECKING, final

if TYPE_CHECKING:
    from pathlib import Path


@final
class GitCheckoutQuery:
    """Read Git's worktree, index, and excludes metadata."""

    __slots__ = ()

    @staticmethod
    def read(root: Path, *args: str) -> str | None:
        """Return stdout from a successful Git query, or None on failure."""
        git = shutil.which("git")
        if git is None:
            return None
        result = subprocess.run(  # noqa: S603
            [git, *args], cwd=root, capture_output=True, check=False, timeout=5
        )
        if result.returncode != 0:
            return None
        return os.fsdecode(result.stdout).rstrip("\n")
