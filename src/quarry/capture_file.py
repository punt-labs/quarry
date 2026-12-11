"""One capture file on disk: scrubbed, owner-only, never through a symlink, durable."""

from __future__ import annotations

import logging
import os
import stat
from typing import TYPE_CHECKING, Self, final

from quarry.capture_directory import CaptureDirectory, CaptureSymlinkError
from quarry.capture_outcome import CaptureOutcome, CaptureResult
from quarry.capture_refusals import CaptureIgnoreCheckError, CaptureUnignoredError
from quarry.capture_temp import CaptureTemp
from quarry.failure_reason import FailureReason
from quarry.redacted_failure import RedactedFailure

if TYPE_CHECKING:
    from pathlib import Path

    from quarry.capture import CaptureRequest

logger = logging.getLogger(__name__)


@final
class CaptureFile:
    """Write a request's capture where only its owner can read it, and nowhere else.

    Mode 0600 from the first byte (:class:`~quarry.capture_temp.CaptureTemp`); a
    symlink anywhere in the path, even one planted mid-write, is refused or
    replaced, never followed (every step goes through a descriptor opened by
    :class:`~quarry.capture_directory.CaptureDirectory`); the directory is synced
    after the rename, and a failed sync is a warning.  Any other failure is
    logged by class and frames and is the outcome ``FAILED``: a capture-file
    problem never blocks the ingest it belongs to.
    """

    __slots__ = ("_request", "_unlocked")

    _request: CaptureRequest
    _unlocked: bool

    def __new__(cls, request: CaptureRequest) -> Self:
        """Retain the capture request without writing or acquiring its lock."""
        self = super().__new__(cls)
        self._request = request
        self._unlocked = False
        return self

    def landed(self) -> bool:
        """Write the capture file; return whether one landed."""
        return self.write().outcome is CaptureOutcome.WRITTEN

    @staticmethod
    def path_for(request: CaptureRequest) -> Path:
        """Return the path reserved for this session's Markdown capture."""
        return (
            CaptureDirectory.path_at(request.project_dir)
            / f"session-{request.session_id[:8]}.md"
        )

    def write(self) -> CaptureResult:
        """Scrub the request and write its capture file; say how that ended."""
        try:
            outcome = self._write(self._request.scrubbed_content())
            return CaptureResult(outcome, unlocked=self._unlocked)
        except (CaptureUnignoredError, CaptureIgnoreCheckError) as refused:
            # The user can act on these, so the log says what to do or what git
            # said; an errno alone would read the same as a filesystem that
            # denied the write.  strerror is built from the ignore pattern or
            # from git's message with absolute paths hidden, never the project
            # path.
            name = self._request.capture_path().name
            logger.warning(
                "%s: capture %s not written; %s",
                self._request.label,
                name,
                refused.strerror,
            )
            return CaptureResult(CaptureOutcome.FAILED, refused.CAUSE)
        except Exception as exc:
            logger.error(
                "%s: capture file write failed for %s",
                self._request.label,
                self._request.capture_path().name,
                exc_info=RedactedFailure.of(exc),
            )
            return CaptureResult(CaptureOutcome.FAILED, FailureReason.os_name(exc))

    def _write(self, content: str) -> CaptureOutcome:
        """Write *content* to the capture file; nothing to write is an outcome."""
        if not content:
            return CaptureOutcome.EMPTY
        name = self._request.capture_path().name
        directory = CaptureDirectory(self._request.project_dir)
        try:
            with directory.opened_for_write(name) as fd:
                return self._store(fd, name, content)
        except CaptureSymlinkError:
            logger.warning(
                "capture: a symlink or non-directory in the path of %s; not written",
                name,
            )
            return CaptureOutcome.SYMLINK

    def _store(self, directory: int, name: str, content: str) -> CaptureOutcome:
        """Refuse a symlink at the target, else write through a temp and sync."""
        try:
            mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
        except FileNotFoundError:
            mode = 0
        if stat.S_ISLNK(mode):
            logger.warning("capture: %s is a symlink; not written", name)
            return CaptureOutcome.SYMLINK
        location = str(self._request.capture_path().parent)
        self._unlocked = not CaptureTemp(directory, name, location).commit(content)
        CaptureFile._sync(directory)
        return CaptureOutcome.WRITTEN

    @staticmethod
    def _sync(directory: int) -> None:
        """Flush the directory entry the rename wrote; a failure is only a warning."""
        try:
            os.fsync(directory)
        except OSError as exc:
            logger.warning(
                "capture: could not sync the captures directory: %s",
                FailureReason.os_name(exc),
            )
