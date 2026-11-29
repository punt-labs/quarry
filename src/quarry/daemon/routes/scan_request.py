"""Validate and classify manual versus session-start scan requests."""

from __future__ import annotations

from typing import TYPE_CHECKING, final

from starlette.responses import JSONResponse

from quarry.http_guards import RequestGuards

if TYPE_CHECKING:
    from starlette.requests import Request

    from quarry.daemon.routes.base import RouteGroup

MAX_SYNC_BODY_BYTES = 16 * 1024


@final
class ScanRequest:
    """Share request checks between the manual and automatic scan endpoints."""

    @staticmethod
    def kind(request: Request) -> str:
        """Select the scan policy from the matched endpoint."""
        return "automatic-sync" if request.url.path.endswith("/automatic") else "sync"

    @staticmethod
    async def reject(routes: RouteGroup, request: Request) -> JSONResponse | None:
        """Reject unauthorized, oversized, or malformed requests."""
        error = routes.reject_unauthorized(request)
        if error is not None:
            return error
        error = RequestGuards.check_body_size(request, MAX_SYNC_BODY_BYTES)
        if error is not None:
            return error
        if int(request.headers.get("content-length", "0") or "0") > 0:
            body = await routes.json_object(request)
            if isinstance(body, JSONResponse):
                return body
        return None
