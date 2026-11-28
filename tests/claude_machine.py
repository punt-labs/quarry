"""A tmp_path machine: ``~/.claude.json``, the plugin registry, and a user plugin."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Self, final

from quarry.doctor_mcp import ClaudeCodeMcp
from quarry.user_scope_shadow import UserScopeShadow

if TYPE_CHECKING:
    from pathlib import Path

PLUGIN_KEY = "quarry@punt-labs"


@final
class ClaudeMachine:
    """Lay out Claude Code's two state files under one directory."""

    __slots__ = ("_root",)

    _root: Path

    def __new__(cls, root: Path) -> Self:
        self = super().__new__(cls)
        self._root = root
        return self

    @property
    def claude_json(self) -> Path:
        return self._root / ".claude.json"

    @property
    def registry(self) -> Path:
        return self._root / ".claude" / "plugins" / "installed_plugins.json"

    def project(self, name: str) -> Path:
        path = self._root / "work" / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def write_claude_json(self, config: dict[str, object]) -> None:
        self.claude_json.write_text(json.dumps(config), encoding="utf-8")

    def write_registry(self, extra: list[dict[str, object]] | None = None) -> None:
        """Write a registry holding a valid user-scope install plus *extra* entries."""
        install = self._root / "cache" / "quarry" / "4.0.0"
        manifest = install / ".claude-plugin" / "plugin.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(
            json.dumps({"mcpServers": {"quarry": {"command": "quarry"}}}),
            encoding="utf-8",
        )
        user: dict[str, object] = {
            "scope": "user",
            "version": "4.0.0",
            "installPath": str(install),
        }
        self.registry.parent.mkdir(parents=True, exist_ok=True)
        self.registry.write_text(
            json.dumps({"version": 2, "plugins": {PLUGIN_KEY: [user, *(extra or [])]}}),
            encoding="utf-8",
        )

    def shadow(self) -> UserScopeShadow:
        return UserScopeShadow(ClaudeCodeMcp(self.registry))
