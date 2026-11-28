"""Tests for reporting the quarry plugin installs outside user scope."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from quarry.project_plugin_installs import ProjectPluginInstalls
from quarry.prune_outcome import PluginInstall, PruneKind

_KEY = "quarry@punt-labs"


def _registry(tmp_path: Path, entries: object) -> Path:
    path = tmp_path / "installed_plugins.json"
    path.write_text(json.dumps({"plugins": {_KEY: entries}}), encoding="utf-8")
    return path


def test_each_non_user_install_is_reported_with_its_scope_and_path(
    tmp_path: Path,
) -> None:
    registry = _registry(
        tmp_path,
        [
            {"scope": "user", "version": "4.0.0"},
            {"scope": "project", "projectPath": "/a", "version": "3.9.1"},
            {"scope": "local", "projectPath": "/b"},
        ],
    )

    result = ProjectPluginInstalls(registry).report()

    assert result.installs == (
        PluginInstall("project", "/a"),
        PluginInstall("local", "/b"),
    )


def test_the_user_scope_install_alone_reports_nothing(tmp_path: Path) -> None:
    registry = _registry(tmp_path, [{"scope": "user"}])

    assert ProjectPluginInstalls(registry).report().kind is PruneKind.ABSENT


def test_an_entry_without_a_scope_is_not_a_user_install(tmp_path: Path) -> None:
    registry = _registry(tmp_path, [{"projectPath": "/a"}])

    assert ProjectPluginInstalls(registry).report().installs == (
        PluginInstall("unknown", "/a"),
    )


def test_an_install_without_a_project_path_is_still_reported(tmp_path: Path) -> None:
    registry = _registry(tmp_path, [{"scope": "project"}])

    assert ProjectPluginInstalls(registry).report().installs == (
        PluginInstall("project", ""),
    )


def test_the_registry_is_never_rewritten(tmp_path: Path) -> None:
    registry = _registry(tmp_path, [{"scope": "project", "projectPath": "/a"}])
    before = registry.read_bytes()

    ProjectPluginInstalls(registry).report()

    assert registry.read_bytes() == before


@pytest.mark.parametrize("text", ["{not json", '{"plugins": []}'])
def test_an_unreadable_registry_is_a_problem_not_an_exception(
    tmp_path: Path, text: str
) -> None:
    registry = tmp_path / "installed_plugins.json"
    registry.write_text(text, encoding="utf-8")

    result = ProjectPluginInstalls(registry).report()

    assert result.problems
    assert result.installs == ()


def test_a_missing_plugin_key_reports_nothing(tmp_path: Path) -> None:
    registry = tmp_path / "installed_plugins.json"
    registry.write_text(json.dumps({"plugins": {}}), encoding="utf-8")

    assert ProjectPluginInstalls(registry).report().kind is PruneKind.ABSENT
