"""Background orchestration for a directory registration's lifecycle.

The HTTP route layer (:class:`~quarry.daemon.routes.registrations.RegistrationRoutes`)
parses the request and delegates the multi-step background work here: writing the
registry, tearing down + purging subsumed collections, installing the parent
watch, and purging a deregistered collection's chunks through the queue.  Keeping
this off the route class leaves each with a single responsibility.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Self, final

from starlette.concurrency import run_in_threadpool

from quarry.daemon.purge_service import CollectionPurger
from quarry.daemon.refusal_aware_terminal import RefusalAwareTerminal
from quarry.daemon.registration_decision import RegistrationDecision

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from quarry.daemon.context import DaemonContext
    from quarry.daemon.task_state import TaskState

logger = logging.getLogger(__name__)


@final
class RegistrationLifecycle:
    """Run the register/deregister background tasks: registry, watch, purge."""

    __slots__ = ("_ctx",)

    _ctx: DaemonContext

    def __new__(cls, ctx: DaemonContext) -> Self:
        """Share registry, watch, and purge operations through one daemon context."""
        self = super().__new__(cls)
        self._ctx = ctx
        return self

    def begin(self, body: Mapping[str, object]) -> TaskState:
        """Start a task for the registry decision or the full registration."""
        return self._ctx.tasks.begin(RegistrationDecision.kind(body))

    async def run_register(
        self, state: TaskState, resolved: Path, collection: str
    ) -> None:
        """Execute register_directory in the background and update *state*."""
        with RefusalAwareTerminal.for_task(state).record():
            reg, subsumed = await run_in_threadpool(
                RegistrationDecision.commit,
                self._ctx.settings.registry_path,
                resolved,
                collection,
            )
            decision = RegistrationDecision(state, reg, subsumed)
            decision.publish()
            # Tear down + purge each subsumed collection BEFORE installing the
            # parent watch.  directories.collection is UNIQUE, so re-registering a
            # collection under a wider directory puts the parent's OWN name in
            # `subsumed`: its old (narrower-root) rows were deleted in-transaction
            # and the wider row committed.  Purging first clears the stale chunks;
            # only then does start_watching install the watch and submit the fresh
            # full-tree scan, so the scan owns the collection on a clean slate — no
            # orphans, and never a torn-down parent watch.  A purge the saturated
            # queue defeats leaves orphans behind, so surface the failed children.
            failed = [
                child
                for child in subsumed
                if not await self._teardown_subsumed(child, parent=collection)
            ]
            self._ctx.watch_loop.start_watching(collection, resolved)
            decision.finish(failed)

    async def run_purge(self, state: TaskState, collection: str) -> None:
        """Purge a deregistered collection's chunks THROUGH the queue."""
        with RefusalAwareTerminal.for_task(state).record():
            purge = await CollectionPurger(self._ctx).purge(
                collection, "deregister-purge"
            )
            deleted = purge.results.get("deleted", 0)
            purged = state.results | {"deleted_chunks": deleted}
            if purge.status == "failed":
                # Symmetric with _teardown_subsumed: a shed deregister-purge would
                # otherwise orphan the collection's chunks with no backstop (the
                # rows are gone from the registry, so reconcile never revisits it).
                # Defer it so the reconcile drains the orphan when the queue frees.
                self._ctx.watch_loop.defer_purge(collection)
                state.record(purged)
                state.fail(purge.error or "purge failed")
            else:
                state.complete(purged)

    async def _teardown_subsumed(self, collection: str, *, parent: str) -> bool:
        """Stop watching a subsumed child and purge its now-orphaned chunks.

        The child's ``directories`` row was deleted by the parent registration,
        so an in-flight ``FileIndexJob`` for it would FK-fail into orphan chunks
        in the dead collection; stopping the watch also prevents a double-index.

        Return whether the purge completed.  A saturated queue can defeat it; the
        failure is logged, reported, AND deferred for a reconcile-driven retry —
        the one backstop, since reconcile-drop tears the watch down but never
        purges — so an unpurged child is never swallowed into a clean success.
        """
        self._ctx.watch_loop.stop_watching(collection)
        # force ONLY the same-name self-subsume child (child collection == the
        # parent's own collection): widening /root over /root/sub "docs" re-registers
        # "docs", and its clean-slate purge MUST delete the old narrower-root chunks
        # the re-check would otherwise skip as "registered". It is safe — awaited
        # before start_watching, directories.collection UNIQUE, no same-name race.
        # A DIFFERENTLY-named subsumed child keeps force=False so the _superseded
        # re-check protects it: if a different directory re-registered that freed
        # name after this teardown snapshot, the purge no-ops instead of wiping it.
        purge = await CollectionPurger(self._ctx).purge(
            collection, "subsume-purge", force=collection == parent
        )
        if purge.status == "failed":
            logger.warning(
                "subsume purge failed for collection %s: %s",
                collection,
                purge.error or "unknown",
            )
            self._ctx.watch_loop.defer_purge(collection)  # retry on next reconcile
            return False
        return True
