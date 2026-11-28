"""The outcome of one attempt to prune quarry leftovers from Claude Code's state."""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from enum import Enum, auto

from quarry.mcp_constants import PLUGIN_KEY
from quarry.results import CheckResult

_CHECK_NAME = "Stray quarry MCP entries"


class PruneKind(Enum):
    """How one :class:`~quarry.user_scope_shadow.UserScopeShadow.prune` resolved."""

    # Something was stripped.
    REMOVED = auto()
    # A genuine no-op: the plugin is absent, the file is absent, or nothing
    # stray was found. Never touched the file.
    ABSENT = auto()
    # ``~/.claude.json`` exists but could not be checked (too large to read
    # safely, or not valid JSON) -- distinct from ABSENT so a user is never told
    # "clean" when the entries' presence was never actually verified.
    UNREADABLE = auto()
    # Something was found and left for the user: a custom ``quarry`` command or
    # remote, a plugin install outside user scope, or an action that could not
    # be finished.
    PRESERVED = auto()


@dataclass(frozen=True, slots=True)
class PluginInstall:
    """One registry entry for the quarry plugin that is not at user scope."""

    scope: str
    project_path: str

    def advice(self) -> str:
        """Return the command that removes this install, and where to run it."""
        scope = shlex.quote(self.scope)
        uninstall = f"claude plugin uninstall {PLUGIN_KEY} --scope {scope}"
        if not self.project_path:
            return f"{uninstall} (in the project it was installed in)"
        return f"cd {shlex.quote(self.project_path)} && {uninstall}"


@dataclass(frozen=True, slots=True)
class PruneOutcome:
    """What one prune stripped, what it left, and what it could not do.

    ``removed`` and ``preserved`` name where ``~/.claude.json`` held a
    ``quarry`` entry: ``"user scope"`` or a project directory. ``installs`` are
    the plugin installs outside user scope; they are reported, never removed,
    because a project-scope install is recorded in that project's own settings
    file. ``problems`` carries one sentence per action that did not happen.
    ``detail`` is why ``~/.claude.json`` could not be checked, when it could
    not.
    """

    detail: str = ""
    removed: tuple[str, ...] = ()
    preserved: tuple[str, ...] = ()
    installs: tuple[PluginInstall, ...] = ()
    problems: tuple[str, ...] = ()

    @property
    def kind(self) -> PruneKind:
        """Return the one-word summary of this outcome."""
        if self.detail:
            return PruneKind.UNREADABLE
        if self.removed:
            return PruneKind.REMOVED
        if self.preserved or self.installs or self.problems:
            return PruneKind.PRESERVED
        return PruneKind.ABSENT

    @staticmethod
    def stray_entries(where: tuple[str, ...]) -> str:
        """Return ``N stray quarry MCP entries (paths)`` for the scopes in *where*."""
        noun = "entry" if len(where) == 1 else "entries"
        return f"{len(where)} stray quarry MCP {noun} ({', '.join(where)})"

    def merged_with(self, other: PruneOutcome) -> PruneOutcome:
        """Return the outcome of *self* followed by *other*."""
        return PruneOutcome(
            detail=self.detail or other.detail,
            removed=self.removed + other.removed,
            preserved=self.preserved + other.preserved,
            installs=self.installs + other.installs,
            problems=self.problems + other.problems,
        )

    def message(self) -> str:
        """Return the ``quarry doctor`` report line for this outcome."""
        parts: list[str] = []
        if self.removed:
            parts.append(f"removed {self.stray_entries(self.removed)}")
        if self.preserved:
            noun = "entry" if len(self.preserved) == 1 else "entries"
            where = ", ".join(self.preserved)
            parts.append(
                f"left {len(self.preserved)} custom 'quarry' MCP {noun} in "
                f"~/.claude.json ({where}); remove by hand if stale "
                "('claude mcp remove quarry --scope user', or '--scope local' "
                "from inside the project)"
            )
        if self.installs:
            noun = "install" if len(self.installs) == 1 else "installs"
            fixes = "; ".join(install.advice() for install in self.installs)
            parts.append(
                f"found {len(self.installs)} quarry plugin {noun} outside user "
                f"scope; to remove, run: {fixes}"
            )
        parts.extend(self.problems)
        if self.detail:
            parts.append(
                f"could not check ~/.claude.json for stray entries ({self.detail})"
            )
        return "; ".join(parts) or "nothing to prune"

    def as_check_result(self) -> CheckResult:
        """Return the ``quarry doctor`` entry for this outcome.

        A warning (``required=False``), never a hard failure: stray entries are
        cosmetic, not a broken install. It does not pass while anything is left
        for the user to look at -- an unreadable file, an unfinished action, a
        custom entry, or an install outside user scope.
        """
        is_clean = not (self.detail or self.problems or self.preserved or self.installs)
        return CheckResult(
            name=_CHECK_NAME,
            passed=is_clean,
            message=self.message(),
            required=False,
        )
