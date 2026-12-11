"""What the daemon already holds for the mission round memories being synced."""

from __future__ import annotations

from typing import Self, final

from quarry.mission_review import FiledReview


@final
class StoredRound:
    """A filed round: its first page and whether every page was indexed.

    The first page holds everything the sync compares — the identity header
    and the ``Filed review:`` line — so later pages are never read. A filing
    the daemon indexed only partly is still identified by its first page, and
    reads as incomplete rather than as an error, so the sync can repair it.
    """

    __slots__ = ("_complete", "_first_page")

    _first_page: str
    _complete: bool

    def __new__(cls, first_page: str, *, complete: bool) -> Self:
        """Hold the stored first page and whether the filing is whole."""
        self = super().__new__(cls)
        self._first_page = first_page
        self._complete = complete
        return self

    @property
    def header(self) -> str:
        """Return the stored first line — the round's identity."""
        lines = self._first_page.lstrip().splitlines()
        return lines[0].strip() if lines else ""

    @property
    def review(self) -> FiledReview | None:  # None: filed before the review line
        """Return the review the stored filing records."""
        return FiledReview.find(self._first_page)

    def needs_refile(self, composed: FiledReview) -> bool:
        """Return whether a round composing *composed* should replace this filing.

        An incomplete filing is always replaced. A complete one is replaced
        only when *composed* supersedes what it holds, so the write can only
        put back the same review or a fuller one.
        """
        stored = FiledReview.find(self._first_page)
        return not self._complete or composed.supersedes(stored)
