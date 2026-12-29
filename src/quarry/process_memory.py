"""The memory this process holds, as the host platform accounts for it."""

from __future__ import annotations

import ctypes
import os
import platform
from pathlib import Path
from typing import ClassVar, Self, final

from quarry.api.health import MemoryHealth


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
        """Return the current figure, or why it is unavailable; never raise OSError.

        The reason is served unauthenticated on ``/health``, so it names no path.
        """
        # Not sys.platform: mypy narrows on it and rejects the other branch.
        if platform.system() == "Darwin":
            return self._footprint()
        return self._resident()

    def describe(self) -> str:
        """Return the current figure as a labelled line for the log."""
        return self.read().describe()

    @staticmethod
    def _footprint() -> MemoryHealth:
        info = _RusageInfoV0()
        libc = ctypes.CDLL(None, use_errno=True)
        # Flavor 0 selects RUSAGE_INFO_V0.
        if libc.proc_pid_rusage(os.getpid(), 0, ctypes.byref(info)) != 0:
            return MemoryHealth(
                kind="physical_footprint",
                unit="bytes",
                unavailable_reason=os.strerror(ctypes.get_errno()),
            )
        return MemoryHealth(
            kind="physical_footprint", unit="bytes", value=info.ri_phys_footprint
        )

    def _resident(self) -> MemoryHealth:
        try:
            with self._status_path.open() as f:
                line = next((ln for ln in f if ln.startswith("VmRSS:")), None)
        except OSError as exc:
            return self._no_rss(exc.strerror or type(exc).__name__)
        if line is None:
            return self._no_rss("no VmRSS line")
        match line.split():
            case [_, kib, "kB"] if kib.isdecimal():
                return MemoryHealth(kind="rss", unit="bytes", value=int(kib) * 1024)
            case _:
                return self._no_rss("malformed VmRSS line")

    @staticmethod
    def _no_rss(reason: str) -> MemoryHealth:
        return MemoryHealth(kind="rss", unit="bytes", unavailable_reason=reason)
