"""The sync route: enqueue a scan per registered collection onto the watch loop."""

from __future__ import annotations

from typing import final

from starlette.requests import Request
from starlette.responses import JSONResponse

from quarry.daemon.routes.base import RouteGroup
from quarry.daemon.routes.scan_request import ScanRequest


@final
class SyncRoutes(RouteGroup):
    """Serve the sync request — enqueue collection scans, always 202 (DES-045)."""

    async def sync(self, request: Request) -> JSONResponse:
        """Accept a sync request and enqueue a scan per registered collection.

        DES-045 drops the DES-026 409: with the watch loop always active a 409
        would reject every explicit sync the moment the daemon indexes anything.
        The request instead enqueues ``CollectionSyncJob``(s) behind the live
        watch work and returns 202 + task_id — the same poll-to-completion shape
        the CLI already uses.  The ``reject_if_running`` 409 stays on
        optimize/backfill, which are genuine singletons with no per-collection
        queue.  The 202 body and ``/v1/tasks`` schema are byte-identical to
        before; only the failure mode (409 → transparent enqueue) changed.
        """
        error = await ScanRequest.reject(self, request)
        if error is not None:
            return error
        state = self.ctx.tasks.begin(ScanRequest.kind(request))
        return self.accept(state, self.ctx.watch_loop.request_scan(state))
