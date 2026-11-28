"""One bounded ``claude`` subprocess invocation."""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar


@dataclass(frozen=True, slots=True)
class ClaudeCall:
    """The path and deadline shared by every ``claude`` subprocess invocation."""

    # Long enough for a slow machine, short enough that an install never hangs;
    # the total bounds every call one operation makes.
    TIMEOUT_S: ClassVar[float] = 60.0
    TOTAL_TIMEOUT_S: ClassVar[float] = 120.0

    claude_path: str
    deadline: float

    @classmethod
    def starting_now(cls, claude_path: str) -> ClaudeCall:
        """Return a call whose total budget starts now."""
        return cls(claude_path, time.monotonic() + cls.TOTAL_TIMEOUT_S)

    def run(
        self, *argv: str, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        """Run ``claude`` with *argv* before the deadline (the one S603 site).

        *cwd* matters to a project-scope command, which Claude Code keys by
        the directory it runs in. Output is decoded as UTF-8 with replacement,
        so bytes that are not text cannot raise.
        """
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            elapsed = self.TOTAL_TIMEOUT_S - remaining
            raise subprocess.TimeoutExpired([self.claude_path, *argv], elapsed)
        timeout = min(self.TIMEOUT_S, remaining)
        return subprocess.run(  # noqa: S603
            [self.claude_path, *argv],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=cwd,
        )
