"""The memory this process holds, as the host platform accounts for it."""

from __future__ import annotations

import ctypes
import logging
import os
import platform
import threading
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


@final
class ProcessMemory:
    """Read this process's memory: physical footprint on macOS, RSS on Linux.

    RSS on macOS omits compressed and swapped pages, so a daemon holding
    gigabytes can look small; the physical footprint counts them.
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
        return self._resident()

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

    def _resident(self) -> MemoryHealth:
        path = self._status_path
        try:
            # Any process name may sit in this file; only the VmRSS digits matter.
            with path.open(encoding="utf-8", errors="replace") as f:
                line = next((ln for ln in f if ln.startswith("VmRSS:")), None)
            if line is None:
                return self._unavailable("rss", "no VmRSS line", None, path)
            match line.split():
                case [_, kib, "kB"] if kib.isdecimal():
                    return MemoryHealth(kind="rss", unit="bytes", value=int(kib) * 1024)
                case _:
                    pass
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            return self._unavailable("rss", reason, exc.errno, path)
        except ValueError:  # more digits than int() accepts
            pass
        return self._unavailable("rss", "malformed VmRSS line", None, path)

    @staticmethod
    def _unavailable(
        kind: Literal["physical_footprint", "rss"],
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
