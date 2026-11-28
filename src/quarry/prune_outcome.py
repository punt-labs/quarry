"""The outcome of one attempt to prune quarry leftovers from Claude Code's state."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto

from quarry.results import CheckResult

_CHECK_NAME = "Stray quarry MCP entries"


class PruneKind(Enum):
    """How one :class:`~quarry.user_scope_shadow.UserScopeShadow.prune` resolved."""

    # Something was stripped or uninstalled.
    REMOVED = auto()
    # A genuine no-op: the plugin is absent, the file is absent, or nothing
    # stray was found. Never touched the file.
    ABSENT = auto()
    # ``~/.claude.json`` exists but could not be checked (too large to read
    # safely, or not valid JSON) -- distinct from ABSENT so a user is never told
    # "clean" when the entries' presence was never actually verified.
    UNREADABLE = auto()
    # Entries were found that were left in place: a custom ``quarry`` command
    # or remote the user set, or an install that could not be removed.
    PRESERVED = auto()


@dataclass(frozen=True, slots=True)
class PruneOutcome:
    """What one prune stripped, what it left, and what it could not do.

    ``removed`` and ``preserved`` name where ``~/.claude.json`` held a
    ``quarry`` entry: ``"user scope"`` or a project directory. ``uninstalled``
    names the project directories whose project-scope plugin install was
    removed. ``problems`` carries one sentence per action that did not happen.
    ``detail`` is why ``~/.claude.json`` could not be checked, when it could
    not.
    """

    detail: str = ""
    removed: tuple[str, ...] = ()
    preserved: tuple[str, ...] = ()
    uninstalled: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()

    @property
    def kind(self) -> PruneKind:
        """Return the one-word summary of this outcome."""
        if self.detail:
            return PruneKind.UNREADABLE
        if self.removed or self.uninstalled:
            return PruneKind.REMOVED
        if self.preserved or self.problems:
            return PruneKind.PRESERVED
        return PruneKind.ABSENT

    def merged_with(self, other: PruneOutcome) -> PruneOutcome:
        """Return the outcome of *self* followed by *other*."""
        return PruneOutcome(
            detail=self.detail or other.detail,
            removed=self.removed + other.removed,
            preserved=self.preserved + other.preserved,
            uninstalled=self.uninstalled + other.uninstalled,
            problems=self.problems + other.problems,
        )

    def message(self) -> str:
        """Return the ``quarry doctor`` report line for this outcome."""
        parts = [
            *self._counted(
                "removed {} stray quarry MCP {}",
                self.removed,
                ("entry", "entries"),
            ),
            *self._counted(
                "uninstalled {} project-scope quarry plugin {}",
                self.uninstalled,
                ("install", "installs"),
            ),
            *self._counted(
                "left {} custom 'quarry' MCP {} in ~/.claude.json",
                self.preserved,
                ("entry", "entries"),
                "; remove by hand if stale ('claude mcp remove quarry --scope "
                "user', or '--scope local' from inside the project)",
            ),
            *self.problems,
        ]
        if self.detail:
            parts.append(
                f"could not check ~/.claude.json for stray entries ({self.detail})"
            )
        return "; ".join(parts) or "nothing to prune"

    def as_check_result(self) -> CheckResult:
        """Return the ``quarry doctor`` entry for this outcome.

        Always ``passed=True`` -- an unreadable ``~/.claude.json`` or a stubborn
        install says so in its own message rather than failing the check, since
        a stray entry is cosmetic, not a broken install.
        """
        return CheckResult(
            name=_CHECK_NAME, passed=True, message=self.message(), required=False
        )

    @staticmethod
    def _counted(
        template: str,
        where: tuple[str, ...],
        nouns: tuple[str, str],
        advice: str = "",
    ) -> list[str]:
        """Return the one clause counting *where*, or nothing when it is empty."""
        if not where:
            return []
        noun = nouns[0] if len(where) == 1 else nouns[1]
        return [f"{template.format(len(where), noun)} ({', '.join(where)}){advice}"]
