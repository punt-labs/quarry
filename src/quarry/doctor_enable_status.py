"""The doctor's report on whether a directory has quarry enabled."""

from __future__ import annotations

from pathlib import Path
from typing import Self, final

from quarry.enablement_state import Activation
from quarry.results import CheckResult

__all__ = ["EnableStatus"]


@final
class EnableStatus:
    """Report the effective repository marker independently of the daemon."""

    __slots__ = ("_cwd",)

    _cwd: str

    def __new__(cls, cwd: str) -> Self:
        """Bind the directory to report on."""
        self = super().__new__(cls)
        self._cwd = cwd
        return self

    def result(self) -> CheckResult:
        """Return the check naming the marker that decided effective enablement."""
        state = Activation.governing(Path(self._cwd))
        return self._check(state.describe(), passed=state.enabled)

    @staticmethod
    def _check(message: str, *, passed: bool) -> CheckResult:
        return CheckResult(
            name="Sync enable", passed=passed, message=message, required=False
        )
