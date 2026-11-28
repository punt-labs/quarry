"""Add or remove one bare ``@``-import line in a ``CLAUDE.md`` host file."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self, final

from quarry.atomic_file import AtomicFile
from quarry.claude_import_document import ClaudeImportDocument
from quarry.file_lock import FileLock

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["ClaudeMdImport"]


@final
class ClaudeMdImport:
    r"""Reconcile a single ``@``-import line inside a user-owned ``CLAUDE.md``.

    The only mutation any tool may make to a ``CLAUDE.md`` is to add or remove
    one bare ``@``-import line (tool-enable-disable.md § 2.1). This class owns
    exactly that mutation for one host file and one import string:

    * **Serialized** — an exclusive ``flock`` on a sibling ``.lock`` file wraps
      the whole read-modify-write, so two concurrent ``enable`` runs cannot lose
      one update (§ 2.4). The atomic rename below prevents a torn file but not a
      lost update; the lock closes that gap, which the vox reference lacks.
    * **Idempotent, terminator-insensitive** — presence is decided by matching
      the canonical line against each host line *net of its terminator*, so a
      CRLF host does not carry a spurious ``\r`` that defeats a byte-exact
      compare. ``register`` appends only if absent; ``prune`` removes every
      match (collapsing an accidental duplicate to zero).
    * **Top-level only** — a match inside a fenced (```` ``` ````/``~~~``) or an
      indented (tab or ≥4 spaces) code block is ignored by both the presence
      scan and the removal, because Claude Code resolves ``@``-imports only at
      the top level.
    * **Byte-preserving, host EOL** — every byte outside the single import line
      is identical before and after across LF, CRLF, and lone-CR; the appended
      line uses the host file's existing EOL. Delegated to :class:`AtomicFile`.
    """

    __slots__ = ("_file",)

    _file: AtomicFile

    def __new__(cls, path: Path) -> Self:
        """Bind import-line reconciliation to a byte-preserving atomic file."""
        self = super().__new__(cls)
        self._file = AtomicFile(path)
        return self

    @property
    def path(self) -> Path:
        """Return the managed ``CLAUDE.md`` path."""
        return self._file.path

    def register(self, import_line: str) -> bool:
        """Register one top-level import, preserving the host's prose and EOL."""
        ClaudeImportDocument.validate(import_line)
        with FileLock.shared(self._file.path):
            document = ClaudeImportDocument(self._file.read())
            return self._replace(document.register(import_line, self._file.path))

    def prune(self, import_line: str) -> bool:
        """Remove every top-level copy of the import without touching fenced ones."""
        ClaudeImportDocument.validate(import_line)
        with FileLock.shared(self._file.path):
            document = ClaudeImportDocument(self._file.read())
            return self._replace(document.prune(import_line))

    def _replace(self, content: str | None) -> bool:
        if content is None:
            return False
        self._file.replace(content)
        return True
