"""The Claude Code permission rules managed by Quarry and their edit result."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

# Broad allow per surface with exact ask carve-outs (punt-kit permissions.md
# § 6): ask beats allow, so these verbs keep prompting while new safe commands
# work without a rule update. ``login`` retargets the user-global client config
# and sends QUARRY_API_KEY to the chosen host; ``logout`` and ``remote`` change
# that connection; ``install``/``uninstall`` manage the daemon; ``enable`` and
# ``disable`` change permissions in any repo; ``captures``/``skills`` write
# outside the repo; ``mcp`` starts a server; ``delete`` (CLI and MCP) drops
# remembered content that cannot be re-ingested. A global option before the
# verb runs under the broad allow: the ask tier is a safety net, not a security
# boundary (punt-kit DES-039). The deterministic rule set: enable adds every
# missing member, disable removes these exact values (§ 2.8).
QUARRY_RULES: Final[dict[str, tuple[str, ...]]] = {
    "allow": ("Bash(quarry:*)", "mcp__quarry__*", "Skill(quarry:*)"),
    "ask": (
        *(
            f"Bash(quarry {verb}:*)"
            for verb in (
                "login",
                "logout",
                "remote",
                "install",
                "uninstall",
                "enable",
                "disable",
                "captures",
                "skills",
                "mcp",
                "delete",
                "use",
                "prune-mcp-shadow",
            )
        ),
        "mcp__quarry__delete",
    ),
}

# Repo rules an earlier quarry enable granted and this one does not; grant and
# revoke both strip them. ``Bash(quarry -*)`` made ``quarry --version`` prompt.
LEGACY_RULES: Final[dict[str, tuple[str, ...]]] = {"ask": ("Bash(quarry -*)",)}


@dataclass(frozen=True, slots=True)
class PermissionChange:
    """What a grant or revoke did to the project's ``.claude/settings.json``.

    ``changed`` lists the rules added (grant) or removed (revoke); an empty
    tuple with no ``error`` means the file already matched. ``error`` explains
    why the file was left untouched.
    """

    changed: tuple[str, ...] = ()
    error: str = ""
    settings: str = ".claude/settings.json"

    def lines(self, verb: str, *, unchanged: str = "") -> list[str]:
        """Return the summary line: *verb* the changed rules, else *unchanged*."""
        if self.error:
            return [f"  Permissions not changed: {self.error}"]
        if self.changed:
            rules = ", ".join(self.changed)
            suffix = (
                " (this project only)"
                if self.settings.endswith("/settings.json")
                else ""
            )
            return [f"  {verb} {self.settings}{suffix}: {rules}"]
        return [unchanged] if unchanged else []
