"""Publish a committed registry decision independently of watch and purge work."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from quarry.sync_registry import SyncRegistry

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from quarry.daemon.task_state import TaskState
    from quarry.sync_registry import DirectoryRegistration

_DECISION = "register-decision"
_FULL = "register"


@dataclass(frozen=True, slots=True)
class RegistrationDecision:
    """Report one registry commit to a decision-only or full registration task."""

    state: TaskState
    registration: DirectoryRegistration
    subsumed: list[str]

    @staticmethod
    def kind(body: Mapping[str, object]) -> str:
        """Select the task scope from the optional wire flag."""
        return _DECISION if body.get("confirm_registry_only") is True else _FULL

    @staticmethod
    def commit(
        registry_path: Path, resolved: Path, collection: str
    ) -> tuple[DirectoryRegistration, list[str]]:
        """Commit registration and close SQLite on the same background thread."""
        conn = SyncRegistry(registry_path)
        try:
            return conn.register_directory(resolved, collection)
        finally:
            conn.close()

    def publish(self) -> None:
        """Complete a decision-only task as soon as SQLite has committed."""
        if self.state.kind == _DECISION:
            self.state.complete(self._results())

    def finish(self, failed: list[str]) -> None:
        """Report cleanup outcomes for clients awaiting the full registration."""
        if self.state.kind != _DECISION:
            results = self._results()
            if failed:
                results["subsume_purge_failed"] = failed
            self.state.complete(results)

    def _results(self) -> dict[str, object]:
        return {
            "directory": self.registration.directory,
            "collection": self.registration.collection,
            "registered_at": self.registration.registered_at,
            "subsumed": self.subsumed,
        }
