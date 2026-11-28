"""Report the quarry plugin installs outside user scope that the registry lists."""

from __future__ import annotations

from pathlib import Path
from typing import Self, final

from quarry.json_file import JsonFile
from quarry.mcp_constants import PLUGIN_KEY
from quarry.prune_outcome import PluginInstall, PruneOutcome


@final
class ProjectPluginInstalls:
    """List each non-user-scope quarry plugin install in Claude Code's registry.

    Claude Code lists one registry entry per scope the plugin is installed at.
    The user-scope entry is the install quarry wants; any other entry is a
    second copy, sometimes at an older version, that loads in one project. A
    project-scope install is recorded in that project's own committed
    ``.claude/settings.json``, so quarry never uninstalls it: it names the
    project and the command to run there.
    """

    __slots__ = ("_plugins_path",)

    _plugins_path: Path

    def __new__(cls, plugins_path: Path) -> Self:
        """Select the registry to read."""
        self = super().__new__(cls)
        self._plugins_path = plugins_path
        return self

    def report(self) -> PruneOutcome:
        """Return the installs outside user scope; a failure is a reported problem."""
        try:
            plugins = JsonFile.object_at(
                JsonFile.load(self._plugins_path), "plugins", self._plugins_path
            )
        except (OSError, ValueError) as exc:
            why = JsonFile.why(exc, self._plugins_path)
            return PruneOutcome(
                problems=(f"could not read the plugin registry ({why})",)
            )
        raw = plugins.get(PLUGIN_KEY)
        entries = raw if isinstance(raw, list) else []
        return PruneOutcome(
            installs=tuple(
                PluginInstall(self._scope(entry), self._project_path(entry))
                for entry in entries
                if isinstance(entry, dict) and entry.get("scope") != "user"
            )
        )

    @staticmethod
    def _scope(entry: dict[str, object]) -> str:
        """Return the entry's scope word, or ``unknown`` when it names none."""
        scope = entry.get("scope")
        return scope if isinstance(scope, str) and scope else "unknown"

    @staticmethod
    def _project_path(entry: dict[str, object]) -> str:
        """Return the entry's ``projectPath``, or ``""`` when it has none."""
        path = entry.get("projectPath")
        return path if isinstance(path, str) else ""
