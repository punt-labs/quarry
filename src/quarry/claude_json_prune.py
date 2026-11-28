"""Strip the ``mcpServers.quarry`` entries quarry wrote from ``~/.claude.json``."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Self, final

from quarry.atomic_file import AtomicFile, RenameVetoedError
from quarry.doctor_failure import CheckFailure
from quarry.file_lock import FileLock
from quarry.json_file import ConfigError, JsonFile
from quarry.mcp_constants import MCP_SERVER_NAME as _MCP_SERVER_NAME
from quarry.prune_outcome import PruneOutcome
from quarry.quarry_mcp_entry import QuarryMcpEntry


@dataclass(frozen=True, slots=True)
class _Stamp:
    """The identity of a file's bytes: which file, how big, last modified when."""

    inode: int
    size: int
    mtime_ns: int
    uid: int

    @classmethod
    def of(cls, path: Path) -> Self:
        """Return the stamp of *path*, following a symlink to the real file."""
        info = path.stat()
        return cls(info.st_ino, info.st_size, info.st_mtime_ns, info.st_uid)


@final
class ClaudeJsonPrune:
    """Remove the ``quarry`` MCP entries quarry's installers left in a state file.

    Claude Code resolves a project's own ``mcpServers.quarry`` before the
    plugin's, and the top-level one before both, so each stray entry shadows the
    plugin. Installers that ran ``claude mcp add`` without a scope wrote the
    per-project kind into whatever directory they ran from. The whole file is
    read once per attempt and, when anything was stripped, written once.

    ``~/.claude.json`` is Claude Code's own file, and its writer does not take
    this process's :class:`~quarry.file_lock.FileLock`. So the file is stamped
    before it is read and stamped again by :meth:`AtomicFile.replace` after the
    temp file is written and fsynced, immediately before the rename; a change in
    between discards the attempt and starts over, up to :attr:`_ATTEMPTS`
    times, rather than overwrite what Claude Code just wrote. The check and the
    rename are two system calls, so a write landing between that one ``stat`` and
    that one ``rename`` is still lost; nothing short of a lock Claude Code
    honours closes it.

    Claude Code's state file grows with session history, so it uses a generous
    cap rather than :attr:`JsonFile.MAX_BYTES`, which guards untrusted
    configuration.
    """

    __slots__ = ("_path",)

    # Claude Code's own history-bearing state file has been reported well past
    # the 1 MiB untrusted-config cap (60+ MiB); this bound only rules out a
    # truly pathological file, not a real one.
    _MAX_BYTES: ClassVar[int] = 128 * 1024 * 1024
    _ATTEMPTS: ClassVar[int] = 3
    _USER_SCOPE: ClassVar[str] = "user scope"
    _CHANGED: ClassVar[str] = "~/.claude.json changed while pruning; left as is"

    _path: Path

    def __new__(cls, path: Path) -> Self:
        """Select the state file to prune."""
        self = super().__new__(cls)
        self._path = path
        return self

    def run(self) -> PruneOutcome:
        """Strip the stray entries; report, never raise, when the file fails.

        Every I/O path -- taking the lock, reading, and the atomic write -- is
        caught here so a read-only or full home cannot abort ``quarry
        uninstall`` before the service is removed. ``ValueError`` covers a
        malformed file from :meth:`JsonFile.load`.
        """
        try:
            with FileLock.shared(self._path):
                return self._prune()
        except FileNotFoundError:
            return PruneOutcome()
        except (OSError, ValueError) as exc:
            return PruneOutcome(detail=JsonFile.why(exc, self._path))

    def _prune(self) -> PruneOutcome:
        """Try the read-modify-write until Claude Code stops changing the file."""
        for _ in range(self._ATTEMPTS):
            outcome = self._attempt()
            if outcome is not None:
                return outcome
        return PruneOutcome(problems=(self._CHANGED,))

    def _attempt(self) -> PruneOutcome | None:
        """Return one attempt's outcome, or ``None`` when the file changed under it."""
        stamp = _Stamp.of(self._path)
        config = self._load()
        removed, preserved = self._strip(config)
        if not removed:
            return PruneOutcome(preserved=preserved)
        found = PruneOutcome.stray_entries(removed)
        if os.geteuid() != stamp.uid:
            why = "the file is owned by another user"
            return self._unrewritten(found, why, preserved)
        try:
            text = json.dumps(config, indent=2, ensure_ascii=False, allow_nan=False)
        except (ValueError, RecursionError) as exc:
            # RecursionError: a deeply nested object outruns json's own stack.
            why = f"not writable as JSON: {CheckFailure.detail(exc)}"
            return self._unrewritten(found, why, preserved)
        try:
            AtomicFile(self._path).replace(
                text + "\n", before_rename=lambda: _Stamp.of(self._path) == stamp
            )
        except RenameVetoedError:
            return None
        except OSError as exc:
            return self._unrewritten(found, CheckFailure.detail(exc), preserved)
        return PruneOutcome(removed=removed, preserved=preserved)

    def _load(self) -> dict[str, object]:
        """Return the parsed file; a file gone mid-run raises ``FileNotFoundError``."""
        try:
            return JsonFile.load(self._path, max_bytes=self._MAX_BYTES)
        except ConfigError as exc:
            if isinstance(exc.__cause__, FileNotFoundError):
                raise exc.__cause__ from exc
            raise

    @staticmethod
    def _unrewritten(found: str, why: str, preserved: tuple[str, ...]) -> PruneOutcome:
        """Say what was found but could not be written back, and why."""
        return PruneOutcome(
            preserved=preserved,
            problems=(f"found {found} but could not rewrite ~/.claude.json ({why})",),
        )

    def _strip(
        self, config: dict[str, object]
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Delete the entries quarry wrote from *config*; return (removed, kept)."""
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
        return tuple(removed), tuple(preserved)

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
