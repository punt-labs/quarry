"""Behaviour of :class:`quarry.mission_stored.StoredRound`."""

from __future__ import annotations

from quarry.mission_refile import Disposition
from quarry.mission_review import FiledState
from quarry.mission_stored import StoredRound

_HEADER = "# Mission m-1 — round 1"
_DECIDED_LINE = (
    "Filed state: v1 result=yes review=decision source=contract digest=aaaaaaaaaaaaaaaa"
)
_FULL_LINE = _DECIDED_LINE.replace("review=decision", "review=full")
_PAGE = f"{_HEADER}\n{_DECIDED_LINE}\n\nWorker verdict: pass\n"
_DECIDED = FiledState.required(_PAGE)
_FULL_PAGE = f"{_HEADER}\n{_FULL_LINE}\n"
_FULL = FiledState.required(_FULL_PAGE)


class TestStoredRound:
    def test_header_is_the_first_stored_line(self) -> None:
        stored = StoredRound(f"\n  {_PAGE}", complete=True)
        assert stored.header == "# Mission m-1 — round 1"
        assert stored.holds(_HEADER)
        assert not stored.holds("# Mission m-2 — round 1")

    def test_a_body_edit_that_changes_only_whitespace_still_holds(self) -> None:
        reflowed = f"{_HEADER}\n{_DECIDED_LINE}\n\n\n    Worker   verdict:\n\n pass\n"
        assert StoredRound(reflowed, complete=True).holds(_HEADER)

    def test_the_header_is_compared_exactly_not_whitespace_collapsed(self) -> None:
        stored = StoredRound(_PAGE, complete=True)
        assert not stored.holds("# Mission  m-1 — round 1")
        assert not stored.holds(
            "# Mission m-1 — round 1 "
        )  # trailing space is not stripped from the candidate

    def test_the_candidate_header_is_not_rescrubbed_client_side(self) -> None:
        """The stored header is the daemon's scrubbed text; the candidate is raw."""
        scrubbed = f"# Mission m-1 — round 1 (repo [REDACTED])\n{_DECIDED_LINE}\n"
        raw = "# Mission m-1 — round 1 (repo box.internal.example)"
        assert not StoredRound(scrubbed, complete=True).holds(raw)

    def test_an_empty_document_has_an_empty_header(self) -> None:
        assert StoredRound("", complete=True).header == ""

    def test_the_state_is_read_from_the_first_page(self) -> None:
        assert StoredRound(_PAGE, complete=True).state == _DECIDED

    def test_a_filing_without_the_line_has_no_state(self) -> None:
        assert StoredRound(f"{_HEADER}\n", complete=True).state is None

    def test_the_same_state_is_kept(self) -> None:
        verdict = StoredRound(_PAGE, complete=True).verdict(_PAGE)
        assert verdict.disposition is Disposition.KEEP

    def test_a_fuller_state_is_written(self) -> None:
        verdict = StoredRound(_PAGE, complete=True).verdict(_FULL_PAGE)
        assert verdict.disposition is Disposition.WRITE

    def test_an_incomplete_filing_is_repaired_by_the_same_state(self) -> None:
        verdict = StoredRound(_PAGE, complete=False).verdict(_PAGE)
        assert verdict.disposition is Disposition.WRITE

    def test_an_incomplete_filing_is_refused_a_thinner_state(self) -> None:
        full_page = f"{_HEADER}\n{_FULL_LINE}\n"
        verdict = StoredRound(full_page, complete=False).verdict(_PAGE)
        assert verdict.disposition is Disposition.REFUSE
        assert "partly indexed" in verdict.reason

    def test_a_filing_without_its_first_page_is_refused(self) -> None:
        headless = StoredRound.lost()
        assert headless.holds(_HEADER)
        assert headless.state is None
        verdict = headless.verdict(_PAGE)
        assert verdict.disposition is Disposition.REFUSE
        assert "first page not indexed yet" in verdict.reason
