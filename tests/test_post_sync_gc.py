"""The memory figure in the post-sync GC log line."""

from __future__ import annotations

import logging
import re
import subprocess
import sys

import pytest

from quarry.post_sync_gc import PostSyncGc

_MACOS_ONLY = pytest.mark.skipif(
    sys.platform != "darwin", reason="physical footprint is a macOS measure"
)


def _logged_footprint_mb(caplog: pytest.LogCaptureFixture) -> int:
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="quarry.post_sync_gc"):
        PostSyncGc().run()
    found = re.search(r"footprint: (\d+) MB", caplog.text)
    assert found, caplog.text
    return int(found.group(1))


@_MACOS_ONLY
def test_macos_log_line_reports_the_physical_footprint(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert _logged_footprint_mb(caplog) > 0


@_MACOS_ONLY
def test_macos_footprint_counts_newly_dirtied_memory() -> None:
    # A fresh interpreter: memory released elsewhere in the suite cannot offset it.
    script = (
        "from quarry.process_memory import ProcessMemory\n"
        "print(ProcessMemory().describe())\n"
        "ballast = bytearray(b'x') * (256 << 20)\n"
        "print(ProcessMemory().describe())\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    ).stdout

    before, after = (int(mb) for mb in re.findall(r"footprint: (\d+) MB", out))

    assert after - before >= 200
