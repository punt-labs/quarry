"""What the daemon already holds for the mission round memories being synced."""

from __future__ import annotations

from typing import Self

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

    __slots__ = ("_complete", "_first_page", "_is_lost")

    _first_page: str
    _complete: bool
    _is_lost: bool

    def __new__(cls, first_page: str, *, complete: bool, is_lost: bool = False) -> Self:
        """Hold the stored first page and whether the filing is whole."""
        self = super().__new__(cls)
        self._first_page = first_page
        self._complete = complete
        self._is_lost = is_lost
        return self

    @classmethod
    def lost(cls) -> Self:
        """Hold a filing the listing names whose first page was not indexed.

        Only the listing vouches for it: it named this exact document in this
        collection, so it is this round's filing, and nothing on the daemon
        says what it holds. A sync therefore refuses it: only ``--force``
        rewrites it.
        """
        return cls("", complete=False, is_lost=True)

    @property
    def header(self) -> str:
        """Return the stored first line — the round's identity."""
        return self._first_line(self._first_page)

    @property
    def state(self) -> FiledState | None:  # None: filed before the state line
        """Return the state the stored filing records."""
        return FiledState.read(self._first_page)

    def holds(self, header: str) -> bool:
        """Return whether this filing is the round whose first line is *header*."""
        return self._is_lost or self._first_line(self._first_page) == header

    def verdict(self, body: str) -> Verdict:
        """Return what a round composing *body* does with this filing."""
        if self._is_lost:
            return Verdict.lost_first_page()
        return Verdict.against(
            self._first_page, FiledState.required(body), complete=self._complete
        )

    @staticmethod
    def _first_line(page: str) -> str:
        lines = page.lstrip().splitlines()
        return lines[0].strip() if lines else ""
