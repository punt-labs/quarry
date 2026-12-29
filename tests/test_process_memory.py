"""The structured memory reading behind ``/health`` and the post-sync GC log line."""

from __future__ import annotations

import ctypes
import errno
import platform
from pathlib import Path

import pytest

from quarry.api.health import MemoryHealth
from quarry.process_memory import ProcessMemory


def _on(monkeypatch: pytest.MonkeyPatch, system: str) -> None:
    monkeypatch.setattr(platform, "system", lambda: system)


@pytest.mark.skipif(platform.system() != "Darwin", reason="needs proc_pid_rusage")
def test_macos_reports_the_physical_footprint_in_bytes() -> None:
    reading = ProcessMemory().read()
    assert (reading.kind, reading.unit) == ("physical_footprint", "bytes")
    assert reading.value is not None
    assert reading.value > 1 << 20
    assert reading.unavailable_reason is None


def test_macos_failure_is_reported_as_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FailingLibc:
        @staticmethod
        def proc_pid_rusage(*_args: object) -> int:
            ctypes.set_errno(errno.EPERM)
            return -1

    _on(monkeypatch, "Darwin")
    monkeypatch.setattr(ctypes, "CDLL", lambda *_a, **_k: _FailingLibc())

    reading = ProcessMemory().read()

    assert (reading.kind, reading.value) == ("physical_footprint", None)
    assert reading.unavailable_reason == "Operation not permitted"


def test_linux_reports_rss_in_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _on(monkeypatch, "Linux")
    status = tmp_path / "status"
    status.write_text("Name:\tquarryd\nVmRSS:\t  2048 kB\n")

    reading = ProcessMemory(status).read()

    assert reading == MemoryHealth(kind="rss", unit="bytes", value=2048 * 1024)


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (None, "No such file or directory"),
        ("Name:\tquarryd\n", "no VmRSS line"),
        ("VmRSS:\tgarbage\n", "malformed VmRSS line"),
    ],
)
def test_linux_unreadable_rss_is_reported_as_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    content: str | None,
    reason: str,
) -> None:
    _on(monkeypatch, "Linux")
    status = tmp_path / "status"
    if content is not None:
        status.write_text(content)

    reading = ProcessMemory(status).read()

    assert (reading.kind, reading.value) == ("rss", None)
    # Exact: the reason is served unauthenticated, so it must carry no path.
    assert reading.unavailable_reason == reason


@pytest.mark.parametrize(
    ("reading", "line"),
    [
        (
            MemoryHealth(kind="physical_footprint", unit="bytes", value=830 << 20),
            "footprint: 830 MB",
        ),
        (MemoryHealth(kind="rss", unit="bytes", value=412 << 20), "RSS: 412 MB"),
        (
            MemoryHealth(kind="rss", unit="bytes", unavailable_reason="no VmRSS line"),
            "RSS: unknown (no VmRSS line)",
        ),
    ],
)
def test_reading_describes_itself(reading: MemoryHealth, line: str) -> None:
    assert reading.describe() == line
