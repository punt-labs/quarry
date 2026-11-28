"""Tests for checking a plugin install's manifest declares the quarry server."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from quarry.json_file import ConfigError
from quarry.plugin_manifest import PluginManifest


def _install(tmp_path: Path, manifest: str | None) -> dict[str, object]:
    if manifest is not None:
        path = tmp_path / ".claude-plugin" / "plugin.json"
        path.parent.mkdir(parents=True)
        path.write_text(manifest, encoding="utf-8")
    return {"installPath": str(tmp_path)}


def test_a_manifest_declaring_the_server_passes(tmp_path: Path) -> None:
    entry = _install(tmp_path, json.dumps({"mcpServers": {"quarry": {}}}))

    assert PluginManifest(entry).check().passed is True


@pytest.mark.parametrize("entry", [{}, {"installPath": ""}, {"installPath": 7}])
def test_an_empty_install_path_fails(entry: dict[str, object]) -> None:
    result = PluginManifest(entry).check()

    assert result.passed is False
    assert "empty installPath" in result.message


def test_missing_plugin_files_fail(tmp_path: Path) -> None:
    result = PluginManifest(_install(tmp_path, None)).check()

    assert result.passed is False
    assert "plugin files missing" in result.message


def test_a_manifest_without_the_server_fails(tmp_path: Path) -> None:
    entry = _install(tmp_path, json.dumps({"mcpServers": {"other": {}}}))

    result = PluginManifest(entry).check()

    assert result.passed is False
    assert "missing quarry MCP server" in result.message


def test_a_malformed_manifest_raises_for_the_caller_to_report(
    tmp_path: Path,
) -> None:
    with pytest.raises(ConfigError):
        PluginManifest(_install(tmp_path, "{not json")).check()
