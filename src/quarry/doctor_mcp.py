"""Claude Code's wiring of the quarry MCP server: write it, and check it."""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar, Self, final

from quarry.claude_mcp_registration import ClaudeMcpRegistration
from quarry.home_paths import QuarryHome
from quarry.json_file import ConfigError, JsonFile
from quarry.mcp_constants import PLUGIN_KEY
from quarry.plugin_manifest import PluginManifest
from quarry.plugin_registry_entries import PluginRegistryEntries
from quarry.results import CheckResult


@final
class ClaudeCodeMcp:
    """Claude Code's wiring of the quarry MCP server: write it, and check it."""

    CONFIG_ERROR_PREFIX: ClassVar[str] = "config error: "

    __slots__ = ("_plugins_path",)

    _plugins_path: Path

    def __new__(cls, plugins_path: Path | None = None) -> Self:
        """Select an explicit plugin-registry path or Claude Code's user registry."""
        self = super().__new__(cls)
        self._plugins_path = plugins_path or (
            QuarryHome.home() / ".claude" / "plugins" / "installed_plugins.json"
        )
        return self

    @property
    def registry_path(self) -> Path:
        """Return the plugin registry this instance reads."""
        return self._plugins_path

    def configure(self) -> CheckResult:
        """Register the quarry server -- a no-op when the plugin already declares it.

        The plugin's own ``plugin.json`` declares ``mcpServers.quarry`` ahead
        of a user-scope entry written here, so adding one on top just shadows
        the plugin (tool-enable-disable.md §2.6/§2.8); :meth:`check` passing
        is reported straight through -- only ``--no-plugin`` needs the add,
        which :class:`~quarry.claude_mcp_registration.ClaudeMcpRegistration`
        makes at user scope.

        A `local`-scope entry from an older install shadows the user-scope entry
        for that one project — Claude Code resolves local before user.
        :class:`~quarry.user_scope_shadow.UserScopeShadow` removes every such
        entry quarry's own installers wrote, in any project, and names any
        custom one it leaves; a per-project `.mcp.json` entry is the project's
        own and is never touched.
        """
        if self.check().passed:
            return CheckResult(
                name="Claude Code MCP", passed=True, message="configured (via plugin)"
            )
        return ClaudeMcpRegistration().configure()

    def check(self) -> CheckResult:
        """Check whether quarry MCP is configured in Claude Code (read-only).

        Read the plugin registry directly: ``claude mcp list`` spawns every
        configured MCP server and can exceed the timeout with many plugins.
        ``configure`` checks this registry first. Only the ``--no-plugin``
        fallback writes through ``claude mcp add``, whose store is not read here.
        """
        try:
            if not self._plugins_path.exists():
                return self._failure("no plugin registry found")
            return self._read_registry()
        except (OSError, ValueError) as exc:
            return self._failure(
                f"{self.CONFIG_ERROR_PREFIX}{JsonFile.why(exc, self._plugins_path)}"
            )

    def _read_registry(self) -> CheckResult:
        """Return whether the registry lists a *user-scope* quarry plugin.

        A plugin installed only at project scope (one directory, carrying
        ``projectPath``) does not load for this user globally, so it must
        not satisfy the check any more than an absent entry would -- both
        :meth:`ClaudeCodeMcp.configure`'s skip-the-add decision and
        :meth:`UserScopeShadow.prune`'s delete-the-leftovers decision read
        this same result.
        """
        registry = self._plugins_path
        plugins = JsonFile.object_at(JsonFile.load(registry), "plugins", registry)
        raw_entries = plugins.get(PLUGIN_KEY)
        if not raw_entries:
            return self._failure("not configured (run 'quarry install')")
        if not isinstance(raw_entries, list):
            msg = f"{registry.name}: the quarry plugin entry is malformed"
            raise ConfigError(msg)
        entries = PluginRegistryEntries(raw_entries)
        if not entries.is_well_formed():
            msg = f"{registry.name}: the quarry plugin entry is malformed"
            raise ConfigError(msg)
        user_entry = entries.user_scope()
        if user_entry is None:
            return self._failure("not configured at user scope (run 'quarry install')")
        # Verify the install path contains a valid plugin manifest with an
        # mcpServers entry for quarry.  This catches stale registry entries where
        # the plugin directory was deleted or corrupted.
        return PluginManifest(user_entry).check()

    @staticmethod
    def _failure(message: str) -> CheckResult:
        """Return a non-required, failed ``Claude Code MCP`` CheckResult."""
        return CheckResult(
            name="Claude Code MCP", passed=False, message=message, required=False
        )
