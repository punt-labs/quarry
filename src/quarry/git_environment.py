"""The process environment a git child may inherit."""

from __future__ import annotations

import os
from typing import final


@final
class GitEnvironment:
    """Build the environment for a git child process.

    Every ``GIT_*`` variable is dropped: the caller's ``GIT_DIR``,
    ``GIT_WORK_TREE`` or config overrides would make git answer for some other
    repository, or with rules the checkout's owner does not have. The one
    exception is the commit identity (``GIT_AUTHOR_*``, ``GIT_COMMITTER_*``):
    it cannot redirect git to another repository, and a user who names
    themselves that way could otherwise not commit.
    """

    __slots__ = ()

    _IDENTITY_PREFIXES = ("GIT_AUTHOR_", "GIT_COMMITTER_")

    @staticmethod
    def scrubbed() -> dict[str, str]:
        """Return a copy of ``os.environ`` without any ``GIT_*`` variable."""
        return {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("GIT_")
            or k.startswith(GitEnvironment._IDENTITY_PREFIXES)
        }
