"""Publish a committed registry decision independently of watch and purge work."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Self, final

from starlette.concurrency import run_in_threadpool

from quarry.enablement_state import Activation
from quarry.sync_registry import SyncRegistry

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from quarry.daemon.context import DaemonContext
    from quarry.daemon.task_state import TaskState
    from quarry.sync_registry import DirectoryRegistration

_DECISION = "register-decision"
_FULL = "register"
_PUBLICATION_GRACE_S = 10.0
_PUBLICATION_POLL_S = 0.05


@final
class RegistrationDecision:
    """Report one registry commit to a decision-only or full registration task."""

    __slots__ = ("_registration", "_state", "_subsumed")

    _state: TaskState
    _registration: DirectoryRegistration
    _subsumed: list[str]

    def __new__(
        cls, state: TaskState, registration: DirectoryRegistration, subsumed: list[str]
    ) -> Self:
        """Own a committed registration and the task reporting its decision."""
        self = super().__new__(cls)
        self._state = state
        self._registration = registration
        self._subsumed = subsumed
        return self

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
        if self._state.kind == _DECISION:
            self._state.complete(self._results())

    async def start_watch(self, ctx: DaemonContext, root: Path) -> None:
        """Let the client publish activation before attempting initial admission."""
        if self._state.kind == _DECISION:
            await self._wait_for_activation(root)
            if not await run_in_threadpool(
                self._still_registered, ctx.settings.registry_path
            ):
                return
        await ctx.watch_loop.start_watching(self._registration.collection, root)

    @staticmethod
    async def _wait_for_activation(root: Path) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _PUBLICATION_GRACE_S
        while not Activation.permits_watch(root) and loop.time() < deadline:
            await asyncio.sleep(_PUBLICATION_POLL_S)

    def _still_registered(self, registry_path: Path) -> bool:
        conn = SyncRegistry(registry_path)
        try:
            return (
                conn.get_registration(self._registration.collection)
                == self._registration
            )
        finally:
            conn.close()

    def finish(self, failed: list[str]) -> None:
        """Report cleanup outcomes for clients awaiting the full registration."""
        if self._state.kind != _DECISION:
            results = self._results()
            if failed:
                results["subsume_purge_failed"] = failed
            self._state.complete(results)

    def _results(self) -> dict[str, object]:
        return {
            "directory": self._registration.directory,
            "collection": self._registration.collection,
            "registered_at": self._registration.registered_at,
            "subsumed": self._subsumed,
        }
