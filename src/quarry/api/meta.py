"""Server-meta contracts: liveness and aggregate status."""

from __future__ import annotations

from pydantic import BaseModel

from quarry.api.health import FdHealth, FinalizeHealth, MemoryHealth


class HealthResponse(BaseModel):
    """The daemon's liveness and readiness snapshot (unversioned; auth-exempt).

    Carries liveness (``status``), process uptime, warm/ready ``state``, the wire
    ``api_version`` a client negotiates against, the running ``quarry_version``,
    and the daemon's own file-descriptor headroom and memory.
    """

    status: str
    uptime_seconds: float
    state: str
    api_version: str
    quarry_version: str
    # ``None`` in two benign cases. The daemon's own fd scan raised — EMFILE, or
    # a platform with no fd directory — so it emits ``fd: null`` rather than
    # 500-ing the endpoint on the exhaustion this field exists to surface. Or a
    # client parses an older daemon whose response predates this field, and the
    # default maps that absent key to ``None`` (the upgrade-before-reinstall window).
    fd: FdHealth | None = None
    # ``None`` only when parsing an older daemon whose response predates the field.
    finalize: FinalizeHealth | None = None
    # ``None`` only when parsing an older daemon; a failed reading is an object
    # with a null ``value``, never an absent field.
    memory: MemoryHealth | None = None


class StatusResponse(BaseModel):
    """The aggregate status over the daemon's single database."""

    document_count: int
    collection_count: int
    chunk_count: int
    registered_directories: int
    database_path: str
    embedding_model: str
    provider: str
    embedding_dimension: int
    # Bytes: the tables' on-disk size, their live-data estimate, and the free space
    # on the filesystem. None distinguishes a measurement failure from a measured
    # zero; status stays readable on a sick machine (doctor is the authoritative gate).
    disk_bytes: int | None = None
    live_bytes: int | None = None
    free_disk_bytes: int | None = None
