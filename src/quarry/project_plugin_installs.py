"""Remove the project-scope installs of the quarry plugin through Claude Code."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Self, final

from quarry.claude_call import ClaudeCall
from quarry.doctor_failure import CheckFailure
from quarry.doctor_mcp import ClaudeCodeMcp
from quarry.json_file import JsonFile
from quarry.prune_outcome import PruneOutcome

# Runs ``claude`` with these arguments from this directory.
PluginRunner = Callable[[tuple[str, ...], Path], subprocess.CompletedProcess[str]]


@final
class ProjectPluginInstalls:
    """Uninstall each project-scope quarry plugin the registry lists.

    Claude Code lists one registry entry per scope the plugin is installed at.
    The user-scope entry is the install quarry wants; a project-scope entry is a
    second copy, sometimes at an older version, that loads in one directory. The
    registry belongs to Claude Code, so each copy is removed with ``claude
    plugin uninstall --scope project`` run from the directory that scope is
    keyed by, never by editing the registry.
    """

    __slots__ = ("_plugins_path", "_runner")

    _plugins_path: Path
    _runner: PluginRunner | None

    def __new__(cls, plugins_path: Path, runner: PluginRunner | None = None) -> Self:
        """Select the registry to read and how to run ``claude`` (default: PATH)."""
        self = super().__new__(cls)
        self._plugins_path = plugins_path
        self._runner = runner
        return self

    def uninstall(self) -> PruneOutcome:
        """Uninstall every project-scope install; report, never raise, failures."""
        try:
            projects = self._project_paths()
        except (OSError, ValueError) as exc:
            why = JsonFile.why(exc, self._plugins_path)
            return PruneOutcome(
                problems=(f"could not read the plugin registry ({why})",)
            )
        outcome = PruneOutcome()
        runner: PluginRunner | None = None
        for project in dict.fromkeys(projects):
            if not project or not Path(project).is_dir():
                outcome = outcome.merged_with(self._unreachable(project))
                continue
            runner = runner or self._runner or self._claude_runner()
            if runner is None:
                return outcome.merged_with(self._no_claude(projects))
            outcome = outcome.merged_with(self._uninstall_in(runner, project))
        return outcome

    def _project_paths(self) -> tuple[str, ...]:
        """Return each project-scope entry's ``projectPath`` (empty if it has none)."""
        plugins = JsonFile.object_at(
            JsonFile.load(self._plugins_path), "plugins", self._plugins_path
        )
        raw = plugins.get(ClaudeCodeMcp.PLUGIN_KEY)
        if not isinstance(raw, list):
            return ()
        return tuple(
            path if isinstance(path := entry.get("projectPath"), str) else ""
            for entry in raw
            if isinstance(entry, dict) and entry.get("scope") == "project"
        )

    @staticmethod
    def _unreachable(project: str) -> PruneOutcome:
        """Say that an install has no directory to uninstall from."""
        if not project:
            return PruneOutcome(
                problems=("a project-scope quarry plugin install has no projectPath",)
            )
        return PruneOutcome(
            problems=(f"{project}: directory is gone; its quarry plugin install stays",)
        )

    @staticmethod
    def _no_claude(projects: tuple[str, ...]) -> PruneOutcome:
        """Say that no ``claude`` was found to remove the remaining installs."""
        where = ", ".join(path for path in projects if path)
        return PruneOutcome(
            problems=(
                f"claude CLI not found on PATH; quarry plugin installs stay ({where})",
            )
        )

    @staticmethod
    def _claude_runner() -> PluginRunner | None:
        """Return a runner for the ``claude`` on PATH, or ``None`` without one."""
        claude_path = shutil.which("claude")
        if claude_path is None:
            return None
        call = ClaudeCall.starting_now(claude_path)
        return lambda argv, cwd: call.run(*argv, cwd=cwd)

    @staticmethod
    def _uninstall_in(runner: PluginRunner, project: str) -> PruneOutcome:
        """Uninstall the project-scope install keyed by *project*."""
        argv = (
            "plugin",
            "uninstall",
            ClaudeCodeMcp.PLUGIN_KEY,
            "--scope",
            "project",
        )
        try:
            result = runner(argv, Path(project))
        except (OSError, subprocess.TimeoutExpired) as exc:
            why = CheckFailure.detail(exc)
        else:
            if result.returncode == 0:
                return PruneOutcome(uninstalled=(project,))
            why = (
                CheckFailure.cause(result.stderr)
                or CheckFailure.cause(result.stdout)
                or f"exit {result.returncode}"
            )
        return PruneOutcome(
            problems=(f"{project}: could not uninstall its quarry plugin ({why})",)
        )
