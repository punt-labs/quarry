"""Recognize a ``quarry`` MCP server entry that quarry's own installers wrote."""

from __future__ import annotations

import re
from pathlib import Path
from typing import ClassVar, Self, final


@final
class QuarryMcpEntry:
    """One ``mcpServers.quarry`` value, and whether quarry itself wrote it.

    Every installer quarry has shipped registered the server by running
    ``quarry mcp``: directly, through ``uvx`` under either package name, or
    through an ``sh -c`` script that tried ``mcp-proxy`` first. Matching is by
    structure, so an absolute path to the binary still matches, but any
    deviation -- an extra argument, a set environment, a remote URL, an extra
    shell command -- marks the entry as the user's own, which is never deleted.
    """

    __slots__ = ("_raw",)

    _FIELDS: ClassVar[frozenset[str]] = frozenset({"type", "command", "args", "env"})
    _UVX_ARGS: ClassVar[tuple[list[str], ...]] = tuple(
        ["--from", package, "quarry", "mcp"]
        for package in ("quarry-mcp", "punt-quarry")
    )
    # Every clause is `[^;]*`, so a script that chains anything beyond the one
    # proxy attempt and the `quarry mcp` fallback cannot match.
    _PROXY_SCRIPT: ClassVar[re.Pattern[str]] = re.compile(
        r"if command -v mcp-proxy [^;]*; then exec mcp-proxy [^;]*;"
        r" else exec quarry mcp; fi"
    )

    _raw: object

    def __new__(cls, raw: object) -> Self:
        """Wrap the entry exactly as ``~/.claude.json`` holds it."""
        self = super().__new__(cls)
        self._raw = raw
        return self

    def is_quarry_written(self) -> bool:
        """Return whether a quarry installer wrote this entry."""
        raw = self._raw
        if not isinstance(raw, dict) or not self._is_plain_stdio(raw):
            return False
        command, args = raw.get("command"), raw.get("args")
        return (
            isinstance(command, str)
            and isinstance(args, list)
            and self._launches_quarry(Path(command).name, args)
        )

    @classmethod
    def _is_plain_stdio(cls, raw: dict[str, object]) -> bool:
        """Return whether *raw* sets nothing beyond a stdio command line."""
        return (
            set(raw) <= cls._FIELDS
            and raw.get("type", "stdio") == "stdio"
            and not raw.get("env")
        )

    @classmethod
    def _launches_quarry(cls, program: str, args: list[object]) -> bool:
        """Return whether *program* with *args* is one of the installer shapes."""
        if program == "quarry":
            return args == ["mcp"]
        if program == "uvx":
            return args in cls._UVX_ARGS
        return program == "sh" and cls._is_proxy_script(args)

    @classmethod
    def _is_proxy_script(cls, args: list[object]) -> bool:
        """Return whether *args* run the ``mcp-proxy``-then-``quarry mcp`` script."""
        if len(args) != 2 or args[0] != "-c" or not isinstance(args[1], str):
            return False
        return bool(cls._PROXY_SCRIPT.fullmatch(args[1]))
