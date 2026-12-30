"""The structured memory reading behind ``/health`` and the post-sync GC log line."""

from __future__ import annotations

import ctypes
import errno
import logging
import platform
import threading
from pathlib import Path

import pytest
from pydantic import ValidationError

from quarry import process_memory
from quarry.api.health import MemoryHealth
from quarry.process_memory import ProcessMemory


@pytest.fixture(autouse=True)
def _unwarned(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each test a process that has not logged a failed read yet."""
    monkeypatch.setattr(process_memory, "_FIRST_FAILURE", threading.Lock())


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


def test_linux_counts_swapped_pages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _on(monkeypatch, "Linux")
    status = tmp_path / "status"
    status.write_text("Name:\tquarryd\nVmRSS:\t  2048 kB\nVmSwap:\t  1024 kB\n")

    reading = ProcessMemory(status).read()

    assert reading == MemoryHealth(kind="rss_swap", unit="bytes", value=3072 * 1024)


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (None, "No such file or directory"),
        ("Name:\tquarryd\n", "no VmRSS line"),
        ("VmSwap:\t1 kB\n", "no VmRSS line"),
        ("VmRSS:\tgarbage\nVmSwap:\t1 kB\n", "malformed VmRSS line"),
        ("VmRSS:\t1 kB\n", "no VmSwap line"),
        ("VmRSS:\t1 kB\nVmSwap:\tgarbage\n", "malformed VmSwap line"),
        ("VmRSS:\t1 kB\nVmSwap:\t1 MB\n", "malformed VmSwap line"),
        (f"VmRSS:\t1 kB\nVmSwap:\t{'9' * 5000} kB\n", "malformed VmSwap line"),
    ],
)
def test_linux_unreadable_figure_is_reported_as_unavailable(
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

    assert (reading.kind, reading.value) == ("rss_swap", None)
    # Exact: the reason is served unauthenticated, so it must carry no path.
    assert reading.unavailable_reason == reason


@pytest.mark.parametrize(
    ("reading", "line"),
    [
        (
            MemoryHealth(kind="physical_footprint", unit="bytes", value=830 << 20),
            "footprint: 830 MB",
        ),
        (
            MemoryHealth(kind="rss_swap", unit="bytes", value=412 << 20),
            "RSS+swap: 412 MB",
        ),
        (
            MemoryHealth(
                kind="rss_swap", unit="bytes", unavailable_reason="no VmSwap line"
            ),
            "RSS+swap: unknown (no VmSwap line)",
        ),
    ],
)
def test_reading_describes_itself(reading: MemoryHealth, line: str) -> None:
    assert reading.describe() == line


@pytest.mark.parametrize(
    "fields", [{}, {"value": 1, "unavailable_reason": "no VmRSS line"}]
)
def test_reading_needs_exactly_one_of_value_and_reason(
    fields: dict[str, object],
) -> None:
    with pytest.raises(ValidationError, match="exactly one of"):
        MemoryHealth.model_validate({"kind": "rss_swap", "unit": "bytes"} | fields)


def test_non_utf8_process_name_does_not_hide_the_figure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _on(monkeypatch, "Linux")
    status = tmp_path / "status"
    status.write_bytes(b"Name:\t\xff\xfe\nVmRSS:\t1 kB\nVmSwap:\t0 kB\n")

    assert ProcessMemory(status).read().value == 1024


def test_non_utf8_figure_is_reported_as_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _on(monkeypatch, "Linux")
    status = tmp_path / "status"
    status.write_bytes(b"VmRSS:\t\xff\xfe kB\n")

    assert ProcessMemory(status).read().unavailable_reason == "malformed VmRSS line"


def test_missing_libc_symbol_is_reported_as_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _on(monkeypatch, "Darwin")
    monkeypatch.setattr(ctypes, "CDLL", lambda *_a, **_k: object())

    reading = ProcessMemory().read()

    assert (reading.value, reading.unavailable_reason) == (
        None,
        "proc_pid_rusage is unavailable",
    )


def test_failed_reads_warn_once_with_errno_and_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _on(monkeypatch, "Linux")
    status = tmp_path / "status"

    with caplog.at_level(logging.WARNING, logger="quarry.process_memory"):
        first = ProcessMemory(status).read()
        ProcessMemory(status).read()

    [record] = caplog.records
    assert f"errno={errno.ENOENT}" in record.getMessage()
    assert str(status) in record.getMessage()
    assert str(status) not in first.model_dump_json()


def test_failed_footprint_warns_with_errno(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class _FailingLibc:
        @staticmethod
        def proc_pid_rusage(*_args: object) -> int:
            ctypes.set_errno(errno.EPERM)
            return -1

    _on(monkeypatch, "Darwin")
    monkeypatch.setattr(ctypes, "CDLL", lambda *_a, **_k: _FailingLibc())

    with caplog.at_level(logging.WARNING, logger="quarry.process_memory"):
        ProcessMemory().read()

    [record] = caplog.records
    assert f"errno={errno.EPERM} source=proc_pid_rusage" in record.getMessage()


@pytest.mark.parametrize(
    ("failure", "detail"),
    [
        (OSError("image not found"), "image not found"),
        (AttributeError("symbol not found"), "symbol not found"),
    ],
)
def test_load_failure_warning_says_what_failed(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
    detail: str,
) -> None:
    def _cdll(*_args: object, **_kwargs: object) -> object:
        raise failure

    _on(monkeypatch, "Darwin")
    monkeypatch.setattr(ctypes, "CDLL", _cdll)

    with caplog.at_level(logging.WARNING, logger="quarry.process_memory"):
        reading = ProcessMemory().read()

    [record] = caplog.records
    assert detail in record.getMessage()
    assert reading.unavailable_reason == "proc_pid_rusage is unavailable"
