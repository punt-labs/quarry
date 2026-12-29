"""The memory this process holds, as the host platform accounts for it."""

from __future__ import annotations

import ctypes
import os
import platform
from pathlib import Path
from typing import ClassVar, final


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

    __slots__ = ()

    def describe(self) -> str:
        """Return a labelled figure for a log line, or ``"RSS: unknown"``."""
        # Not sys.platform: mypy narrows on it and rejects the other branch.
        if platform.system() == "Darwin":
            return self._footprint()
        return f"RSS: {self._resident()}"

    @staticmethod
    def _footprint() -> str:
        info = _RusageInfoV0()
        libc = ctypes.CDLL(None, use_errno=True)
        # Flavor 0 selects RUSAGE_INFO_V0.
        if libc.proc_pid_rusage(os.getpid(), 0, ctypes.byref(info)) != 0:
            return f"footprint: unknown ({os.strerror(ctypes.get_errno())})"
        return f"footprint: {info.ri_phys_footprint // (1024 * 1024)} MB"

    @staticmethod
    def _resident() -> str:
        try:
            with Path("/proc/self/status").open() as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        return line.split(":")[1].strip()
        except OSError:
            pass
        return "unknown"
