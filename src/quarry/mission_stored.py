"""What the daemon already holds for the mission round memories being synced."""

from __future__ import annotations

from typing import Self, final, override

from quarry.mission_refile import Verdict
from quarry.mission_review import FiledState


class StoredRound:
    """A filed round: its first page and whether every page was indexed.

    The first page holds everything the sync compares — the identity header
    and the ``Filed state:`` line under it — so later pages are never read. A
    filing the daemon indexed only partly is still identified by its first
    page, and reads as incomplete rather than as an error, so the sync can
    repair it.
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
    def state(self) -> FiledState | None:  # None: filed before the state line
        """Return the state the stored filing records."""
        return FiledState.read(self._first_page)

    def holds(self, header: str) -> bool:
        """Return whether this filing is the round whose first line is *header*."""
        return self.header == header

    def verdict(self, composed: FiledState) -> Verdict:
        """Return what a round composing *composed* does with this filing."""
        return Verdict.between(composed, self.state, complete=self._complete)


@final
class LostFirstPage(StoredRound):
    """A filing the daemon lists as incomplete whose first page was not indexed.

    Only the listing vouches for it: it named this exact document in this
    collection, so it is this round's filing, and nothing on the daemon says
    what it holds. A sync therefore refuses it: only ``--force`` rewrites it.
    """

    __slots__ = ()

    def __new__(cls) -> Self:
        """Hold an incomplete filing with no readable first page."""
        return super().__new__(cls, "", complete=False)

    @override
    def holds(self, header: str) -> bool:
        """Return true: the listing matched the exact name, and no page disagrees."""
        return True

    @override
    def verdict(self, composed: FiledState) -> Verdict:
        """Return a refusal: there is no stored state to compare *composed* against."""
        return Verdict.lost_first_page()
