"""Wire shapes the daemon reports on ``/health``: fd headroom, memory and finalize."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator


class FdHealth(BaseModel):
    """The daemon's open file descriptors against its soft ``RLIMIT_NOFILE``.

    Sampled inside the daemon process, so it is the resident daemon's own fd
    state — the number a health check must report, never the short-lived CLI's.
    """

    open_fds: int = Field(ge=0)
    soft_limit: int = Field(gt=0)


class MemoryHealth(BaseModel):
    """The memory the daemon process holds, labelled by what was measured.

    ``kind`` is the platform's measure: macOS physical footprint, which counts
    compressed and swapped pages, or Linux resident set size plus swap. Exactly
    one of ``value`` and ``unavailable_reason`` is set: a figure, or why there is
    none.
    """

    kind: Literal["physical_footprint", "rss_swap"]
    unit: Literal["bytes"]
    value: int | None = Field(default=None, ge=0)
    unavailable_reason: str | None = None

    @model_validator(mode="after")
    def _figure_or_reason(self) -> Self:
        if (self.value is None) == (self.unavailable_reason is None):
            msg = "exactly one of value and unavailable_reason must be set"
            raise ValueError(msg)
        return self

    def describe(self) -> str:
        """Return the reading as one line, e.g. ``"footprint: 830 MB"``."""
        label = "footprint" if self.kind == "physical_footprint" else "RSS+swap"
        if self.value is None:
            return f"{label}: unknown ({self.unavailable_reason})"
        return f"{label}: {self.value // (1024 * 1024)} MB"


class FinalizeDatabaseHealth(BaseModel):
    """One database's finalize-optimize failure ledger.

    ``consecutive_failures`` is 0 when the last optimize succeeded (or none has
    failed yet); otherwise ``last_error`` is its reason and ``retry_in_seconds``
    is how long the backoff window still has to run.
    """

    database: str
    consecutive_failures: int = Field(ge=0)
    last_error: str
    retry_in_seconds: float = Field(ge=0)


class FinalizeHealth(BaseModel):
    """The finalize-optimize ledger of every database the daemon has finalized."""

    databases: list[FinalizeDatabaseHealth]
