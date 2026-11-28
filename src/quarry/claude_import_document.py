"""Reconcile tool-owned imports in the top-level lines of a Markdown document."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Self, final

from quarry.fence import FenceScanner

if TYPE_CHECKING:
    from pathlib import Path

_TOOL_IMPORT = re.compile(r"@\.punt-labs/(?:local/)?[^/\s]+/CLAUDE\.md")


@final
class ClaudeImportDocument:
    """Retain line spelling and identify the positions outside code blocks."""

    __slots__ = ("_eol", "_fence_open", "_lines", "_top")

    _lines: list[str]
    _top: dict[int, str]
    _fence_open: bool
    _eol: str

    def __new__(cls, content: str) -> Self:
        """Scan the host once and keep its original line endings."""
        self = super().__new__(cls)
        self._lines = content.splitlines(keepends=True)
        scanner = FenceScanner()
        self._top = {
            index: line.rstrip("\r\n")
            for index, line in enumerate(self._lines)
            if not scanner.shields(line)
        }
        self._fence_open = scanner.is_open
        self._eol = self._host_eol(content)
        return self

    def register(self, import_line: str, path: Path) -> str | None:
        """Insert among tool imports, returning no update if already present."""
        if import_line in self._top.values():
            return None
        position = self._insertion_position(import_line)
        if position == len(self._lines) and self._fence_open:
            # A line written inside the open fence would not be an import.
            # Refusing preserves the marker-implies-effective-import invariant.
            msg = (
                f"cannot register import: {path} ends inside an unterminated code fence"
            )
            raise ValueError(msg)
        return self._with_inserted_line(import_line, position)

    def _with_inserted_line(self, import_line: str, position: int) -> str:
        lines = self._lines.copy()
        if position and not lines[position - 1].endswith(("\n", "\r")):
            lines[position - 1] += self._eol
        lines.insert(position, import_line + self._eol)
        return "".join(lines)

    def _insertion_position(self, import_line: str) -> int:
        owned = [i for i, line in self._top.items() if _TOOL_IMPORT.fullmatch(line)]
        position = owned[-1] + 1 if owned else len(self._lines)
        return next((i for i in owned if self._top[i] > import_line), position)

    def prune(self, import_line: str) -> str | None:
        """Remove all top-level copies, returning no update if absent."""
        hits = {i for i, line in self._top.items() if line == import_line}
        if not hits:
            return None
        return "".join(line for i, line in enumerate(self._lines) if i not in hits)

    @staticmethod
    def validate(import_line: str) -> None:
        """Raise ``ValueError`` unless *import_line* is a lone top-level ``@`` line.

        The line is spliced verbatim into the host file, so untrusted text is
        validated at this boundary (PY-EH-1): a padded, multi-line, or non-``@``
        line would inject a blank line, a second import, or inert markdown, and
        a padded line would never match on a later prune.
        """
        if not import_line or import_line.isspace():
            msg = "import line must be non-empty"
            raise ValueError(msg)
        if "\n" in import_line or "\r" in import_line:
            msg = f"import line must be a single line: {import_line!r}"
            raise ValueError(msg)
        if import_line != import_line.strip():
            msg = f"import line has leading/trailing whitespace: {import_line!r}"
            raise ValueError(msg)
        if not import_line.startswith("@"):
            msg = f"import line must begin with '@': {import_line!r}"
            raise ValueError(msg)

    @staticmethod
    def _host_eol(content: str) -> str:
        r"""Return the host's line ending from its FIRST newline: CRLF, lone CR, or LF.

        Detecting the first terminator, not "contains anywhere", keeps a stray
        ``\r`` inside a code block from overriding a mostly-LF file's true ending
        and appending the import with the wrong line separator.
        """
        cr = content.find("\r")
        lf = content.find("\n")
        if cr != -1 and (lf == -1 or cr < lf):
            return "\r\n" if content[cr + 1 : cr + 2] == "\n" else "\r"
        return "\n"
