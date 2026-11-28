"""Tests for one bounded ``claude`` subprocess invocation."""

from __future__ import annotations

import subprocess

import pytest

from quarry.claude_call import ClaudeCall

MP = pytest.MonkeyPatch


def _capture(monkeypatch: MP) -> list[dict[str, object]]:
    seen: list[dict[str, object]] = []

    def run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        seen.append({"argv": argv, **kw})
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("quarry.claude_call.subprocess.run", run)
    return seen


def test_the_call_runs_claude_with_the_argv_and_a_bounded_timeout(
    monkeypatch: MP,
) -> None:
    seen = _capture(monkeypatch)

    ClaudeCall.starting_now("/bin/claude").run("mcp", "list")

    assert seen[0]["argv"] == ["/bin/claude", "mcp", "list"]
    assert seen[0]["timeout"] == ClaudeCall.TIMEOUT_S


def test_each_call_gets_only_the_time_left(monkeypatch: MP) -> None:
    seen = _capture(monkeypatch)
    monkeypatch.setattr("quarry.claude_call.time.monotonic", lambda: 100.0)

    ClaudeCall("/bin/claude", deadline=110.0).run("x")

    assert seen[0]["timeout"] == 10.0


def test_a_spent_budget_raises_a_timeout_without_running_claude(
    monkeypatch: MP,
) -> None:
    seen = _capture(monkeypatch)
    monkeypatch.setattr("quarry.claude_call.time.monotonic", lambda: 200.0)

    with pytest.raises(subprocess.TimeoutExpired):
        ClaudeCall("/bin/claude", deadline=100.0).run("x")

    assert seen == []
