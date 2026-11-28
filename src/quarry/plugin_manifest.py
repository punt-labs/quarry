"""Check that a plugin's install directory carries a valid quarry manifest."""

from __future__ import annotations

from pathlib import Path
from typing import Self, final

from quarry.doctor_failure import CheckFailure
from quarry.json_file import JsonFile
from quarry.mcp_constants import MCP_SERVER_NAME as _MCP_SERVER_NAME
from quarry.results import CheckResult


@final
class PluginManifest:
    """The ``plugin.json`` under one registry entry's ``installPath``.

    A registry entry can outlive its files: the plugin directory deleted or
    corrupted leaves an entry that no longer declares the server.
    """

    __slots__ = ("_entry",)

    _entry: dict[str, object]

    def __new__(cls, entry: dict[str, object]) -> Self:
        """Wrap the registry entry whose install path is checked."""
        self = super().__new__(cls)
        self._entry = entry
        return self

    def check(self) -> CheckResult:
        """Return whether the entry's ``installPath`` has a valid quarry manifest."""
        raw_path = self._entry.get("installPath", "")
        if not raw_path or not isinstance(raw_path, str):
            return self._failure("plugin registry has empty installPath")
        install_path = Path(raw_path)
        plugin_json = install_path / ".claude-plugin" / "plugin.json"
        if not plugin_json.exists():
            return self._failure(
                f"plugin files missing at {CheckFailure.line(install_path.name)}"
            )
        manifest = JsonFile.load(plugin_json)
        servers = JsonFile.object_at(manifest, "mcpServers", plugin_json)
        if _MCP_SERVER_NAME not in servers:
            return self._failure("plugin manifest missing quarry MCP server entry")
        return CheckResult(name="Claude Code MCP", passed=True, message="configured")

    @staticmethod
    def _failure(message: str) -> CheckResult:
        """Return a non-required, failed ``Claude Code MCP`` CheckResult."""
        return CheckResult(
            name="Claude Code MCP", passed=False, message=message, required=False
        )
