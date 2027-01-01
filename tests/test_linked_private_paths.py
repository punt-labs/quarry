"""A symlinked private path is reported, never read through or passed over."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from quarry.api.insights import InsightsResponse
from quarry.config import Settings
from quarry.doctor_recall import RecallDiagnostics
from quarry.install_directories import InstallDirectories
from quarry.recall_capture import RecallCapture
from quarry.recall_insights import RecallInsights
from quarry.recall_telemetry import RecallTelemetry
from quarry.reports import InsightsReport

if TYPE_CHECKING:
    from pathlib import Path


def _linked_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make ``~/.punt-labs`` a symlink to a real directory holding a store."""
    real = tmp_path / "real"
    (real / "quarry" / "logs").mkdir(parents=True)
    (real / "quarry" / "telemetry.db").touch()
    home = tmp_path / "home"
    home.mkdir()
    (home / ".punt-labs").symlink_to(real, target_is_directory=True)
    monkeypatch.setenv("HOME", str(home))
    return home


def test_doctor_fails_and_names_the_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _linked_home(tmp_path, monkeypatch)
    report = RecallDiagnostics.recent_activity(Settings())
    assert not report.passed
    assert f"{home / '.punt-labs'} is a symlink" in report.message


def test_doctor_fails_on_a_linked_log_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _linked_home(tmp_path, monkeypatch)
    report = RecallDiagnostics.diagnostic_log()
    assert not report.passed
    assert f"{home / '.punt-labs'} is a symlink" in report.message


def test_insights_say_unavailable_and_why(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _linked_home(tmp_path, monkeypatch)
    recall = RecallTelemetry(Settings())
    with (
        patch.object(RecallTelemetry, "enabled", new=True),
        patch.object(RecallTelemetry, "database_hash", return_value="scope"),
        caplog.at_level(logging.WARNING),
    ):
        response = RecallInsights.for_daemon(recall)
    assert not response.telemetry_available
    assert "is a symlink" in caplog.text
    assert "Telemetry:        unavailable" in InsightsReport(response).render()


def test_available_is_the_default() -> None:
    assert InsightsResponse().telemetry_available


def test_refused_salt_is_logged_on_retry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    capture = RecallCapture(Settings(), [])
    with (
        patch("quarry.recall_capture.open_telemetry") as opened,
        patch("quarry.recall_capture.load_salt", side_effect=OSError("refused")),
        caplog.at_level(logging.WARNING),
    ):
        opened.return_value.hash_id.return_value.value = ""
        with capture.running():
            capture._retry_at = 0.0  # skip the 30 s cooldown
            capture.target()
    assert "Recall telemetry salt is unavailable" in caplog.text


def test_install_does_not_tick_a_linked_log_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = _linked_home(tmp_path, monkeypatch)
    assert not InstallDirectories.create()
    assert f"{home / '.punt-labs'} is a symlink" in capsys.readouterr().out


def test_logging_failure_names_the_cause_and_still_redacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _linked_home(tmp_path, monkeypatch)
    script = (
        "import logging\n"
        "from quarry.logging_config import LoggingConfig\n"
        "LoggingConfig.hook()\n"
        "logging.getLogger('quarry').warning('Authorization: Bearer s3cretvalue')\n"
    )
    run = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert run.returncode == 0, run.stderr
    assert f"{home / '.punt-labs'} is a symlink".replace(str(home), "~") in run.stderr
    assert "s3cretvalue" not in run.stderr


def test_insights_say_unavailable_when_the_link_predates_the_daemon(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _linked_home(tmp_path, monkeypatch)
    recall = RecallTelemetry(Settings())
    with recall.running(), caplog.at_level(logging.WARNING):
        response = RecallInsights.for_daemon(recall)
    assert not response.telemetry_available
    assert "is a symlink" in caplog.text


def test_logging_survives_an_unsearchable_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    locked = tmp_path / ".punt-labs" / "quarry"
    locked.mkdir(parents=True)
    locked.chmod(0)
    try:
        run = subprocess.run(
            [
                sys.executable,
                "-c",
                "from quarry.logging_config import LoggingConfig\nLoggingConfig.hook()",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
    finally:
        locked.chmod(0o700)
    assert run.returncode == 0, run.stderr
    assert "check the owner and permissions" in run.stderr


def test_unavailable_insights_show_no_metrics() -> None:
    text = InsightsReport(InsightsResponse(telemetry_available=False)).render()
    assert "unavailable" in text
    assert "Total queries" not in text
    assert "0.0" not in text


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anything")
@pytest.mark.parametrize("locked", ["logs", "logs/quarry.log"])
def test_doctor_fails_on_an_unwritable_log(
    locked: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / ".punt-labs" / "quarry"
    (root / "logs").mkdir(parents=True)
    (root / "logs" / "quarry.log").touch()
    (root / locked).chmod(0o500)
    try:
        report = RecallDiagnostics.diagnostic_log()
    finally:
        (root / locked).chmod(0o700)
    assert not report.passed
    assert "not writable" in report.message
