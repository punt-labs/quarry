"""The memory this process holds, as the host platform accounts for it."""

from __future__ import annotations

import ctypes
import logging
import os
import platform
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Literal, Self, final

from quarry.api.health import MemoryHealth

logger = logging.getLogger(__name__)

# Taken by the first failed read and never released: /health is polled, and one
# warning per process is enough to say why the figure is missing.
_FIRST_FAILURE = threading.Lock()


class _RusageInfoV0(ctypes.Structure):
    """Darwin's ``rusage_info_v0`` from ``<sys/resource.h>``."""

    _fields_: ClassVar = [
        ("ri_uuid", ctypes.c_uint8 * 16),
        ("ri_user_time", ctypes.c_uint64),
        ("ri_system_time", ctypes.c_uint64),
        ("ri_pkg_idle_wkups", ctypes.c_uint64),
        ("ri_interrupt_wkups", ctypes.c_uint64),
        ("ri_pageins", ctypes.c_uint64),
        ("ri_wired_size", ctypes.c_uint64),
        ("ri_resident_size", ctypes.c_uint64),
        ("ri_phys_footprint", ctypes.c_uint64),
        ("ri_proc_start_abstime", ctypes.c_uint64),
        ("ri_proc_exit_abstime", ctypes.c_uint64),
    ]


@dataclass(eq=False, repr=False)
class _StatusLineError(ValueError):
    """A status line that yields no figure; the message names no path."""

    problem: str
    name: str

    def __str__(self) -> str:
        return f"{self.problem} {self.name} line"


@final
@dataclass(frozen=True, slots=True)
class _ProcStatus:
    """The ``Name: value`` lines of one ``/proc/<pid>/status`` read."""

    _fields: Mapping[str, str]

    @classmethod
    def parse(cls, lines: Iterable[str]) -> Self:
        """Index *lines* by the name before the colon."""
        split = (line.partition(":") for line in lines)
        return cls({name: rest for name, colon, rest in split if colon})

    def bytes_of(self, name: str) -> int:
        """Return the ``kB`` figure called *name* in bytes, or raise."""
        rest = self._fields.get(name)
        if rest is None:
            raise _StatusLineError("no", name)
        match rest.split():
            case [kib, "kB"] if kib.isdecimal():
                try:
                    return int(kib) * 1024
                except ValueError as exc:  # more digits than int() accepts
                    raise _StatusLineError("malformed", name) from exc
            case _:
                raise _StatusLineError("malformed", name)


@final
class ProcessMemory:
    """Read this process's memory, counting what has been swapped out.

    RSS alone omits swapped pages, so a daemon holding gigabytes can look
    small. macOS reports the physical footprint; Linux adds swap to RSS.
    """

    __slots__ = ("_status_path",)

    _status_path: Path

    def __new__(cls, status_path: Path = Path("/proc/self/status")) -> Self:
        """Read Linux figures from *status_path*; macOS asks the kernel directly."""
        self = super().__new__(cls)
        self._status_path = status_path
        return self

    def read(self) -> MemoryHealth:
        """Return the current figure, or why it is unavailable; never raise.

        The reason is served unauthenticated on ``/health``, so it names no path.
        """
        # Not sys.platform: mypy narrows on it and rejects the other branch.
        if platform.system() == "Darwin":
            return self._footprint()
        return self._resident_and_swapped()

    def describe(self) -> str:
        """Return the current figure as a labelled line for the log."""
        return self.read().describe()

    def _footprint(self) -> MemoryHealth:
        info = _RusageInfoV0()
        source = "proc_pid_rusage"
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            # Flavor 0 selects RUSAGE_INFO_V0.
            failed = libc.proc_pid_rusage(os.getpid(), 0, ctypes.byref(info)) != 0
        except (OSError, AttributeError) as exc:
            reason = f"{source} is unavailable"
            code = exc.errno if isinstance(exc, OSError) else None
            cause = f"{source} ({exc!r})"  # log only; the reason stays fixed
            return self._unavailable("physical_footprint", reason, code, cause)
        if failed:
            code = ctypes.get_errno()
            reason = os.strerror(code)
            return self._unavailable("physical_footprint", reason, code, source)
        return MemoryHealth(
            kind="physical_footprint", unit="bytes", value=info.ri_phys_footprint
        )

    def _resident_and_swapped(self) -> MemoryHealth:
        path = self._status_path
        try:
            # Any process name may sit in this file; only the two figures matter.
            with path.open(encoding="utf-8", errors="replace") as f:
                status = _ProcStatus.parse(f)
            value = status.bytes_of("VmRSS") + status.bytes_of("VmSwap")
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            return self._unavailable("rss_swap", reason, exc.errno, path)
        except _StatusLineError as exc:
            return self._unavailable("rss_swap", str(exc), None, path)
        return MemoryHealth(kind="rss_swap", unit="bytes", value=value)

    @staticmethod
    def _unavailable(
        kind: Literal["physical_footprint", "rss_swap"],
        reason: str,
        code: int | None,
        source: str | Path,
    ) -> MemoryHealth:
        """Return a reading without a figure; log *source*, never serve it."""
        if _FIRST_FAILURE.acquire(blocking=False):
            logger.warning(
                "memory reading unavailable: errno=%s source=%s: %s",
                code,
                source,
                reason,
            )
        return MemoryHealth(kind=kind, unit="bytes", unavailable_reason=reason)
