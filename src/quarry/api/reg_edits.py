"""The HTTP contracts for registering and deregistering directories."""

from __future__ import annotations

from pydantic import BaseModel


class RegisterRequest(BaseModel):
    """Track a directory under the daemon's home directory for sync.

    Confirming only the registry decision lets enable publish its local marker
    after the registry commits without waiting for queued watch and purge work.
    """

    directory: str
    collection: str
    confirm_registry_only: bool = False


class DeregisterRequest(BaseModel):
    """Query parameters for deregistering a collection.

    ``keep_data`` retains indexed chunks; otherwise the deregistered
    collection's chunks are purged as a background task.
    """

    collection: str
    keep_data: bool = False


class DeregisterAccepted(BaseModel):
    """The 202 body for a deregister — carries the removed-file count.

    Distinct from the plain ``TaskAccepted`` because deregister reports
    ``removed`` synchronously (the registry rows are gone before the chunk
    purge task runs).
    """

    task_id: str
    status: str = "accepted"
    removed: int
