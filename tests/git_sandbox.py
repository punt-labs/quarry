"""A throwaway git repository the ratchet tests drive end to end."""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING, Self

if TYPE_CHECKING:
    from pathlib import Path


class GitSandbox:
    """A throwaway git repository the ratchet tests drive end-to-end.

    The merge-base ratchets (``tools/oo_ratchet``, ``tools/coupling``,
    ``tools/suppression``) read the *base-commit* baseline blob via
    ``git show <base>:<file>``, so they can only be exercised faithfully against
    a real commit graph — a mocked ``GitRepo`` drifts from the code it stands in
    for (the recurring remote/local-divergence bug class). This sandbox commits
    real trees so the tests score against genuine base blobs.
    """

    _root: Path

    def __new__(cls, root: Path) -> Self:
        self = super().__new__(cls)
        self._root = root
        self._git("init", "-q")
        self._git("config", "user.email", "ratchet@test.local")
        self._git("config", "user.name", "Ratchet Test")
        self._git("config", "commit.gpgsign", "false")
        return self

    @property
    def root(self) -> Path:
        """Return the repository root directory."""
        return self._root

    def write(self, relpath: str, text: str) -> Path:
        """Write ``text`` to ``relpath`` under the repo, creating parents."""
        path = self._root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def commit(self, message: str) -> str:
        """Stage everything and commit, returning the full commit hash."""
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message)
        return self._git("rev-parse", "HEAD").strip()

    def run_git(self, *args: str) -> str:
        """Run an arbitrary git command in the repo and return its stdout.

        Lets a test seed refs the ratchets read — e.g. an
        ``refs/remotes/origin/main`` pointer for the coupling adoption-tripwire
        path — without a real remote.
        """
        return self._git(*args)

    def _git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", *args],
            cwd=self._root,
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout
