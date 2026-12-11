"""Behaviour of :class:`quarry.mission_stored.StoredRound`."""

from __future__ import annotations

from quarry.mission_review import FiledReview
from quarry.mission_stored import StoredRound

_FULL = FiledReview("full reflection", "rmh", "pivot")
_DECIDED = FiledReview("decision", "rmh", "pivot")
_PAGE = f"# Mission m-1 — round 1\n\nWorker verdict: pass\n{_DECIDED.line()}\n"


class TestStoredRound:
    def test_header_is_the_first_stored_line(self) -> None:
        stored = StoredRound(f"\n  {_PAGE}", complete=True)
        assert stored.header == "# Mission m-1 — round 1"

    def test_an_empty_document_has_an_empty_header(self) -> None:
        assert StoredRound("", complete=True).header == ""

    def test_the_review_line_is_read_from_the_first_page(self) -> None:
        assert StoredRound(_PAGE, complete=True).review == _DECIDED

    def test_a_filing_without_the_line_has_no_review(self) -> None:
        assert StoredRound("# Mission m-1 — round 1\n", complete=True).review is None

    def test_the_same_review_needs_no_refile(self) -> None:
        assert not StoredRound(_PAGE, complete=True).needs_refile(_DECIDED)

    def test_a_fuller_review_needs_a_refile(self) -> None:
        assert StoredRound(_PAGE, complete=True).needs_refile(_FULL)

    def test_an_incomplete_filing_needs_a_refile_even_with_the_same_review(
        self,
    ) -> None:
        assert StoredRound(_PAGE, complete=False).needs_refile(_DECIDED)
