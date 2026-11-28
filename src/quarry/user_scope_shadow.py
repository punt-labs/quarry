"""Prune the quarry leftovers that shadow or duplicate the Claude Code plugin."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self, final

from quarry.claude_json_prune import ClaudeJsonPrune
from quarry.home_paths import QuarryHome
from quarry.project_plugin_installs import PluginRunner, ProjectPluginInstalls
from quarry.prune_outcome import PruneOutcome

if TYPE_CHECKING:
    from quarry.doctor_mcp import ClaudeCodeMcp


@final
class UserScopeShadow:
    """Prune what older quarry installers left beside the Claude Code plugin.

    The quarry plugin owns the server (tool-enable-disable.md §2.6/§2.8), so a
    stray ``mcpServers.quarry`` entry -- top-level or per-project -- shadows it,
    and a project-scope plugin install lists quarry a second time. Both go, but
    only when the plugin is confirmed registered at user scope: the
    ``--no-plugin`` path and a project-scope-only install still need their own
    entry. This collaborator of :class:`~quarry.doctor_mcp.ClaudeCodeMcp` owns
    the cleanup, not plugin registration; :class:`ClaudeJsonPrune` edits
    ``~/.claude.json`` and :class:`ProjectPluginInstalls` asks Claude Code to
    uninstall the extra plugin copies.
    """

    __slots__ = ("_plugin", "_runner")

    _plugin: ClaudeCodeMcp
    _runner: PluginRunner | None

    def __new__(cls, plugin: ClaudeCodeMcp, runner: PluginRunner | None = None) -> Self:
        """Select the plugin-scope check and how to run Claude Code's CLI."""
        self = super().__new__(cls)
        self._plugin = plugin
        self._runner = runner
        return self

    def prune(self) -> PruneOutcome:
        """Remove the leftovers; a no-op, never an error, when not applicable.

        Opportunistic: nothing is touched when the plugin is not registered at
        user scope. Otherwise the two cleanups are independent, so one failing
        never stops the other, and neither raises -- a failure is reported in
        the outcome so ``quarry uninstall`` still removes the service.
        """
        if not self._plugin.check().passed:
            return PruneOutcome()
        state_file = QuarryHome.home() / ".claude.json"
        return ClaudeJsonPrune(state_file).run().merged_with(self._project_installs())

    def _project_installs(self) -> PruneOutcome:
        """Uninstall the project-scope copies of the plugin."""
        registry = self._plugin.registry_path
        return ProjectPluginInstalls(registry, self._runner).uninstall()
