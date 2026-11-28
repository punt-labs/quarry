"""Prune the quarry leftovers that shadow or duplicate the Claude Code plugin."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self, final

from quarry.claude_json_prune import ClaudeJsonPrune
from quarry.doctor_mcp import ClaudeCodeMcp
from quarry.home_paths import QuarryHome
from quarry.project_plugin_installs import ProjectPluginInstalls
from quarry.prune_outcome import PruneOutcome

if TYPE_CHECKING:
    from quarry.results import CheckResult


@final
class UserScopeShadow:
    """Prune what older quarry installers left beside the Claude Code plugin.

    The quarry plugin owns the server (tool-enable-disable.md §2.6/§2.8), so a
    stray ``mcpServers.quarry`` entry -- top-level or per-project -- shadows it,
    and a plugin install outside user scope lists quarry a second time. The
    entries go, but only when the plugin is confirmed registered at user scope:
    the ``--no-plugin`` path and a project-scope-only install still need their
    own entry. The extra installs are reported with the command that removes
    them, not removed: a project-scope install lives in that project's tracked
    settings file. :class:`ClaudeJsonPrune` edits ``~/.claude.json`` and
    :class:`ProjectPluginInstalls` reads the registry.
    """

    __slots__ = ("_plugin",)

    _plugin: ClaudeCodeMcp

    def __new__(cls, plugin: ClaudeCodeMcp) -> Self:
        """Select the plugin-scope check that gates the cleanup."""
        self = super().__new__(cls)
        self._plugin = plugin
        return self

    def prune(self) -> PruneOutcome:
        """Remove the stray entries and report the extra installs; never raise.

        Opportunistic: nothing is touched when the plugin is not registered at
        user scope. An unreadable plugin registry is not "not registered" -- it
        is reported, so a damaged registry never reads as a clean machine.
        """
        check = self._plugin.check()
        if not check.passed:
            return self._skipped(check)
        state_file = QuarryHome.home() / ".claude.json"
        stray = ClaudeJsonPrune(state_file).run()
        return stray.merged_with(
            ProjectPluginInstalls(self._plugin.registry_path).report()
        )

    @staticmethod
    def _skipped(check: CheckResult) -> PruneOutcome:
        """Return the outcome of a prune the failed *check* ruled out."""
        prefix = ClaudeCodeMcp.CONFIG_ERROR_PREFIX
        if not check.message.startswith(prefix):
            return PruneOutcome()
        why = check.message.removeprefix(prefix)
        return PruneOutcome(problems=(f"skipped: plugin registry unreadable ({why})",))
