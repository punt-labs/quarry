"""Name why a capture write was refused when the ignore rule was the reason."""

from __future__ import annotations

import errno
import os
import re
from typing import TYPE_CHECKING, ClassVar, Self

if TYPE_CHECKING:
    import subprocess

# A quoted absolute path is hidden through the last matching quote on the line,
# since a directory name may hold the quote itself (O'Brien).  A bare one may
# hold spaces and git marks no end, so everything after it on the line goes;
# the line is short and over-hiding costs less than leaking a directory name.
_ABSOLUTE = re.compile(r"""(?P<quote>['"])/.*(?P=quote)|(?<![^\s(])/.*""")


class CaptureUnignoredError(PermissionError):
    """The checkout does not ignore the captures directory; none is written.

    The user can fix this one by adding the rule, so the log names the remedy.
    """

    CAUSE: ClassVar[str] = "not ignored by git"


class CaptureIgnoreCheckError(OSError):
    """Git could not say whether the captures directory is ignored; none is written.

    Distinct from :class:`CaptureUnignoredError`: no rule is known to be
    missing, so the user is told what git said, not to edit .gitignore.
    """

    CAUSE: ClassVar[str] = "ignore check failed"

    @classmethod
    def from_git(
        cls, args: tuple[str, ...], result: subprocess.CompletedProcess[bytes]
    ) -> Self:
        """Name the command and git's first stderr line, with absolute paths hidden.

        The message reaches a log line, which must not carry where the user's
        projects live.
        """
        lines = os.fsdecode(result.stderr).strip().splitlines()
        said = (
            _ABSOLUTE.sub(r"\g<quote><path>\g<quote>", lines[0])
            if lines
            else "no message"
        )
        msg = f"git {args[0]} exited {result.returncode}: {said}"
        return cls(errno.EIO, msg)
