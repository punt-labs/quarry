"""Find the work tree git reports for a checkout whose ``.git`` git accepts."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Self, final

from quarry.shadow._git import GitRunner

if TYPE_CHECKING:
    from quarry.git_marker import GitMarker


@final
class WorktreeTop:
    """The top level of the checkout one ``.git`` entry stands for.

    ``core.worktree`` can move the work tree away from the directory holding
    ``.git``, and ethos takes git's answer from the session directory. Git's
    answer is only trusted when it is about this entry and about a tree that
    contains the session directory; otherwise the directory holding the entry
    is the root.
    """

    __slots__ = ("_marker", "_start")

    _marker: GitMarker
    _start: Path

    def __new__(cls, marker: GitMarker, start: Path) -> Self:
        """Bind the ``.git`` entry whose checkout is wanted and the session start."""
        self = super().__new__(cls)
        self._marker = marker
        self._start = start
        return self

    def resolve(self) -> Path:
        """Return git's top level for the entry, else the entry's directory."""
        directory = self._marker.directory
        reported = self._reported()
        if reported is None:
            return directory
        git_dir, top = reported
        is_ours = self._opens_the_entry(git_dir) and self._start.is_relative_to(top)
        return top if is_ours else directory

    def _reported(self) -> tuple[Path, Path] | None:
        """Return git's ``(git dir, top level)``, or ``None`` when it will not say.

        Output is read unstripped and split on newlines only: a checkout path may
        end in a space or hold a Unicode line separator.
        """
        code, out = GitRunner(self._start).run(
            [
                "git",
                "rev-parse",
                "--path-format=absolute",
                "--git-dir",
                "--show-toplevel",
            ],
            strip=False,
        )
        lines = out.removesuffix("\n").split("\n")
        if code != 0 or len(lines) != 2:
            return None
        git_dir, top = lines
        return Path(git_dir), Path(top).resolve()

    def _opens_the_entry(self, git_dir: Path) -> bool:
        """Return whether git opened this entry rather than skipping it."""
        try:
            return git_dir.samefile(self._marker.git_directory())
        except (OSError, ValueError):
            return False
