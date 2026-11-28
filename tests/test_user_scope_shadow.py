"""Tests for the coordinator that prunes quarry leftovers beside the plugin."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from quarry.prune_outcome import PruneKind
from tests.claude_machine import PLUGIN_KEY, ClaudeMachine
from tests.home_only import HomeOnly
from tests.test_quarry_mcp_entry import WRITTEN_BY_QUARRY

MP = pytest.MonkeyPatch


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: MP) -> ClaudeMachine:
    HomeOnly.apply(monkeypatch, tmp_path)
    return ClaudeMachine(tmp_path)


def _stray_in(project: Path) -> dict[str, object]:
    return {
        "projects": {
            str(project): {"mcpServers": {"quarry": WRITTEN_BY_QUARRY["bare"]}}
        }
    }


def test_stray_entries_and_outside_installs_are_both_reported(
    machine: ClaudeMachine,
) -> None:
    project = machine.project("app")
    machine.write_claude_json(_stray_in(project))
    machine.write_registry(
        [{"scope": "project", "projectPath": str(project), "version": "3.9.1"}]
    )

    result = machine.shadow().prune()

    assert result.removed == (str(project),)
    assert [i.scope for i in result.installs] == ["project"]


def test_without_the_user_scope_plugin_nothing_is_touched(
    machine: ClaudeMachine,
) -> None:
    project = machine.project("app")
    machine.write_claude_json(_stray_in(project))
    original = machine.claude_json.read_text(encoding="utf-8")
    machine.registry.parent.mkdir(parents=True, exist_ok=True)
    machine.registry.write_text(
        json.dumps(
            {
                "plugins": {
                    PLUGIN_KEY: [{"scope": "project", "projectPath": str(project)}]
                }
            }
        ),
        encoding="utf-8",
    )

    result = machine.shadow().prune()

    assert result.kind is PruneKind.ABSENT
    assert machine.claude_json.read_text(encoding="utf-8") == original


def test_a_missing_registry_is_nothing_to_prune(machine: ClaudeMachine) -> None:
    assert machine.shadow().prune().kind is PruneKind.ABSENT


@pytest.mark.parametrize("text", ["{not json", '{"plugins": []}'])
def test_an_unreadable_registry_is_reported_not_called_clean(
    machine: ClaudeMachine, text: str
) -> None:
    machine.registry.parent.mkdir(parents=True, exist_ok=True)
    machine.registry.write_text(text, encoding="utf-8")

    result = machine.shadow().prune()

    assert result.kind is PruneKind.PRESERVED
    assert any(
        problem.startswith("skipped: plugin registry unreadable (")
        for problem in result.problems
    )
    assert result.message() != "nothing to prune"
