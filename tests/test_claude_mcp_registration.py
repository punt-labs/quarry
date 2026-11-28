"""Tests for the ``--no-plugin`` registration through ``claude mcp add``."""

from __future__ import annotations

import subprocess

import pytest

from quarry.claude_mcp_registration import ClaudeMcpRegistration

MP = pytest.MonkeyPatch
_WHICH = "quarry.claude_mcp_registration.shutil.which"


def test_without_claude_on_path_the_registration_fails_cleanly(
    monkeypatch: MP,
) -> None:
    monkeypatch.setattr(_WHICH, lambda _n: None)

    result = ClaudeMcpRegistration().configure()

    assert result.passed is False
    assert "not found" in result.message


def test_the_add_registers_at_user_scope(monkeypatch: MP) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(_WHICH, lambda _n: "/bin/claude")
    monkeypatch.setattr("quarry.claude_call.subprocess.run", run)

    result = ClaudeMcpRegistration().configure()

    assert result.passed is True
    assert calls == [
        [
            "/bin/claude",
            "mcp",
            "add",
            "quarry",
            "--scope",
            "user",
            "--",
            "quarry",
            "mcp",
        ]
    ]


def test_a_claude_that_cannot_run_is_a_failed_check_not_an_exception(
    monkeypatch: MP,
) -> None:
    def boom(_argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        raise OSError(8, "exec format error")

    monkeypatch.setattr(_WHICH, lambda _n: "/bin/claude")
    monkeypatch.setattr("quarry.claude_call.subprocess.run", boom)

    result = ClaudeMcpRegistration().configure()

    assert result.passed is False
    assert "could not be run" in result.message
