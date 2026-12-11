"""Behaviour of :class:`quarry.mission_review.FiledReview`."""

from __future__ import annotations

import pytest

from quarry.mission_records import MissionRound
from quarry.mission_review import FiledReview
from tests.mission_fixtures import Rounds

_NONE = FiledReview("none")
_DECIDED = FiledReview("decision", "rmh", "pivot")
_FULL = FiledReview("full reflection", "rmh", "pivot")
_OVERRULED = FiledReview("decision", "djb", "continue")


class TestLine:
    @pytest.mark.parametrize("review", [_NONE, _DECIDED, _FULL])
    def test_the_line_reads_back_as_the_same_review(self, review: FiledReview) -> None:
        body = f"# Mission m-1 — round 1\n\n{review.line()}\n\n## Worker report\n"
        assert FiledReview.find(body) == review

    def test_a_body_without_the_line_has_none(self) -> None:
        assert FiledReview.find("# Mission m-1 — round 1\n") is None

    def test_a_composed_body_must_carry_the_line(self) -> None:
        with pytest.raises(ValueError, match="no 'Filed review:' line"):
            FiledReview.required("# Mission m-1 — round 1\n")


class TestOf:
    def test_a_round_with_its_reflection_files_it_in_full(self) -> None:
        review = FiledReview.of(Rounds.full())
        assert review.kind == "full reflection"

    def test_a_round_with_neither_files_no_review(self) -> None:
        assert FiledReview.of(MissionRound(1, Rounds.result(), None)) == _NONE


class TestSupersedes:
    def test_the_same_review_does_not_supersede_itself(self) -> None:
        assert not _DECIDED.supersedes(_DECIDED)
        assert not _FULL.supersedes(_FULL)

    def test_the_full_reflection_supersedes_its_own_decision(self) -> None:
        assert _FULL.supersedes(_DECIDED)

    def test_the_decision_never_supersedes_its_own_full_reflection(self) -> None:
        assert not _DECIDED.supersedes(_FULL)

    def test_a_different_decision_supersedes_whatever_was_filed(self) -> None:
        assert _OVERRULED.supersedes(_FULL)
        assert _OVERRULED.supersedes(_NONE)
        assert _NONE.supersedes(_FULL)

    def test_an_unmarked_filing_is_replaced_only_by_the_full_reflection(
        self,
    ) -> None:
        assert _FULL.supersedes(None)
        assert not _DECIDED.supersedes(None)
        assert not _NONE.supersedes(None)
