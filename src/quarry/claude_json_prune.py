"""Strip the ``mcpServers.quarry`` entries quarry wrote from ``~/.claude.json``."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import ClassVar, Self, final

from quarry.atomic_file import AtomicFile
from quarry.file_lock import FileLock
from quarry.json_file import JsonFile
from quarry.mcp_constants import MCP_SERVER_NAME as _MCP_SERVER_NAME
from quarry.prune_outcome import PruneOutcome
from quarry.quarry_mcp_entry import QuarryMcpEntry


@final
class ClaudeJsonPrune:
    """Remove the ``quarry`` MCP entries quarry's installers left in a state file.

    Claude Code resolves a project's own ``mcpServers.quarry`` before the
    plugin's, and the top-level one before both, so each stray entry shadows the
    plugin. Installers that ran ``claude mcp add`` without a scope wrote the
    per-project kind into whatever directory they ran from. The whole file is
    read once and, when anything was stripped, written once.

    Claude Code's primary state file grows with session history, so it uses a
    generous cap rather than :attr:`JsonFile.MAX_BYTES`, which guards untrusted
    configuration.
    """

    __slots__ = ("_path",)

    # Claude Code's own history-bearing state file has been reported well past
    # the 1 MiB untrusted-config cap (60+ MiB); this bound only rules out a
    # truly pathological file, not a real one.
    _MAX_BYTES: ClassVar[int] = 128 * 1024 * 1024
    _USER_SCOPE: ClassVar[str] = "user scope"

    _path: Path

    def __new__(cls, path: Path) -> Self:
        """Select the state file to prune."""
        self = super().__new__(cls)
        self._path = path
        return self

    def run(self) -> PruneOutcome:
        """Strip the stray entries; report, never raise, when the file fails.

        ``~/.claude.json`` is Claude Code's own file; this process's
        :class:`~quarry.file_lock.FileLock` only serializes against other punt
        tools, not against Claude Code's own writer, which does not take it. A
        concurrent Claude-Code write landing between the read and the rename can
        still be lost -- accepted because this prune runs only from
        install/doctor/uninstall (rare) and the read-to-write window is the
        smallest it can be.

        Every I/O path -- taking the lock, reading, and the atomic write -- is
        caught here so a read-only or full home cannot abort ``quarry
        uninstall`` before the service is removed. ``ValueError`` covers a
        malformed file from :meth:`JsonFile.load`.
        """
        try:
            with FileLock.shared(self._path):
                return self._strip()
        except (OSError, ValueError) as exc:
            return PruneOutcome(detail=JsonFile.why(exc, self._path))

    def _strip(self) -> PruneOutcome:
        """Delete every entry quarry wrote, under a held lock."""
        if not self._path.exists():
            return PruneOutcome()
        config = JsonFile.load(self._path, max_bytes=self._MAX_BYTES)
        removed: list[str] = []
        preserved: list[str] = []
        for label, servers in self._server_tables(config):
            if _MCP_SERVER_NAME not in servers:
                continue
            if QuarryMcpEntry(servers[_MCP_SERVER_NAME]).is_quarry_written():
                del servers[_MCP_SERVER_NAME]
                removed.append(label)
            else:
                # A user deliberately set a different quarry command or remote.
                # Deleting it would be silent data loss; leave it and say where.
                preserved.append(label)
        if removed:
            AtomicFile(self._path).replace(json.dumps(config, indent=2) + "\n")
        return PruneOutcome(removed=tuple(removed), preserved=tuple(preserved))

    def _server_tables(
        self, config: dict[str, object]
    ) -> Iterator[tuple[str, dict[str, object]]]:
        """Yield each ``mcpServers`` table with the scope it belongs to."""
        top = config.get("mcpServers")
        if isinstance(top, dict):
            yield self._USER_SCOPE, top
        projects = config.get("projects")
        if not isinstance(projects, dict):
            return
        for directory, project in projects.items():
            servers = project.get("mcpServers") if isinstance(project, dict) else None
            if isinstance(servers, dict):
                yield str(directory), servers
