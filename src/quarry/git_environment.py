"""The process environment a git child may inherit."""

from __future__ import annotations

import os
from typing import final


@final
class GitEnvironment:
    """Build the environment for a git child process.

    Only the variables that choose which repository git answers for are
    dropped: a caller's ``GIT_DIR``, ``GIT_WORK_TREE`` or object-store
    overrides would make git act on some other repository. Everything else
    survives, because it is how git reaches the network and who it acts as:
    ``GIT_SSH_COMMAND``, ``GIT_ASKPASS``, ``GIT_SSL_CAINFO``,
    ``GIT_CONFIG_GLOBAL``, ``GIT_CONFIG_COUNT``/``KEY``/``VALUE`` and the
    commit identity. Dropping those would break ``git push`` for anyone who
    configures git that way.
    """

    __slots__ = ()

    _SELECTORS = frozenset(
        {
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_COMMON_DIR",
            "GIT_NAMESPACE",
            "GIT_CEILING_DIRECTORIES",
            "GIT_DISCOVERY_ACROSS_FILESYSTEM",
            "GIT_PREFIX",
        }
    )

    @staticmethod
    def scrubbed() -> dict[str, str]:
        """Return a copy of ``os.environ`` without the repository selectors."""
        return {
            k: v for k, v in os.environ.items() if k not in GitEnvironment._SELECTORS
        }
