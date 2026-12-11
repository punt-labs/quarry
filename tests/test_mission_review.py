"""Behaviour of :class:`quarry.mission_review.FiledState`."""

from __future__ import annotations

import pytest

from quarry.mission_decisions import RoundDecision, RoundDecisions
from quarry.mission_records import MissionRound
from quarry.mission_review import CorruptFiledStateError, FiledState
from tests.mission_fixtures import Rounds

_HEADER = "# Mission m-1 — round 1"


def _state(
    review: str = "full",
    source: str = "contract",
    *,
    result: bool = True,
    who: str = "a",
) -> FiledState:
    body = (
        f"{_HEADER}\nFiled state: v1 result={'yes' if result else 'no'} "
        f"review={review} source={source} digest={who * 16}\n"
    )
    return FiledState.required(body)


_NONE = _state("none", "none")
_DECIDED = _state("decision")
_FULL = _state("full")
_OVERRULED = _state("decision", who="b")
_LOCAL = _state("full", "reflection")
_OTHER_LOCAL = _state("full", "reflection", who="b")


class TestLine:
    @pytest.mark.parametrize("state", [_NONE, _DECIDED, _FULL, _LOCAL])
    def test_the_line_reads_back_as_the_same_state(self, state: FiledState) -> None:
        assert FiledState.read(f"{_HEADER}\n{state.line()}\n\nprose\n") == state

    def test_a_body_without_the_line_has_no_state(self) -> None:
        assert FiledState.read(f"{_HEADER}\n\nWorker verdict: pass\n") is None

    def test_a_line_indented_under_the_header_still_reads(self) -> None:
        body = f"{_HEADER}\n   {_FULL.line()}  \n\nprose\n"
        assert FiledState.read(body) == _FULL

    def test_a_line_moved_off_line_two_is_corruption(self) -> None:
        body = f"{_HEADER}\n\nprose\n{_FULL.line()}\n"
        with pytest.raises(
            CorruptFiledStateError, match="not directly under the header"
        ):
            FiledState.read(body)

    def test_a_second_line_below_the_real_one_is_corruption(self) -> None:
        body = f"{_HEADER}\n{_FULL.line()}\n\n  {_NONE.line()}\n"
        with pytest.raises(
            CorruptFiledStateError, match="not directly under the header"
        ):
            FiledState.read(body)

    @pytest.mark.parametrize(
        "line",
        [
            (
                "Filed state: v2 result=yes review=full source=contract "
                "digest=aaaaaaaaaaaaaaaa"
            ),
            "Filed state: v1 result=maybe review=full source=contract digest=aa",
            "Filed state:",
        ],
    )
    def test_an_unreadable_state_line_raises(self, line: str) -> None:
        with pytest.raises(CorruptFiledStateError, match="unreadable filed state line"):
            FiledState.read(f"{_HEADER}\n{line}\n")

    def test_a_composed_body_must_carry_the_line(self) -> None:
        with pytest.raises(ValueError, match="no 'Filed state:' line"):
            FiledState.required(f"{_HEADER}\n")


class TestOf:
    def test_a_legacy_reflection_is_its_own_source(self) -> None:
        state = FiledState.of(Rounds.full())
        assert (state.review, state.source, state.has_result) == (
            "full",
            "reflection",
            True,
        )

    def test_a_decision_alone_comes_from_the_contract(self) -> None:
        decisions = RoundDecisions((RoundDecision(1, "rmh", "pivot"),), recorded=True)
        state = FiledState.of(MissionRound(1, None, None, decisions))
        assert (state.review, state.source, state.has_result) == (
            "decision",
            "contract",
            False,
        )

    def test_an_admitted_reflection_shares_its_decision_digest(self) -> None:
        decisions = RoundDecisions(
            (RoundDecision(1, "claude", "continue"),), recorded=True
        )
        full = FiledState.of(MissionRound(1, None, Rounds.reflection(), decisions))
        decided = FiledState.of(MissionRound(1, None, None, decisions))
        assert full.source == "contract"
        assert full.digest == decided.digest

    def test_the_line_carries_no_names(self) -> None:
        line = FiledState.of(Rounds.full()).line()
        assert "claude" not in line
        assert "continue" not in line

    def test_a_round_with_neither_files_no_review(self) -> None:
        state = FiledState.of(MissionRound(1, Rounds.result(), None))
        assert (state.review, state.source) == ("none", "none")


class TestReplaces:
    def test_the_same_state_does_not_replace_itself(self) -> None:
        for state in (_NONE, _DECIDED, _FULL, _LOCAL):
            assert not state.replaces(state)

    def test_a_fuller_review_replaces_a_thinner_one(self) -> None:
        assert _FULL.replaces(_DECIDED)
        assert not _DECIDED.replaces(_FULL)

    def test_a_result_replaces_its_absence(self) -> None:
        assert _state("decision").replaces(_state("full", result=False))

    def test_no_review_never_replaces_a_review(self) -> None:
        richer = _state("none", "none", result=True)
        assert not richer.replaces(_state("decision", result=False))
        assert not _NONE.replaces(_LOCAL)

    def test_the_contract_replaces_a_decision_it_overrules(self) -> None:
        assert _OVERRULED.replaces(_FULL)
        assert _OVERRULED.replaces(_LOCAL)

    def test_a_local_reflection_never_replaces_the_contract(self) -> None:
        assert not _LOCAL.replaces(_DECIDED)
        assert not _LOCAL.replaces(_OVERRULED)

    def test_a_changed_local_reflection_replaces_the_old_one(self) -> None:
        assert _OTHER_LOCAL.replaces(_LOCAL)

    def test_a_previous_release_filing_is_replaced_by_any_review_or_result(
        self,
    ) -> None:
        assert _DECIDED.replaces(None)
        assert _state("none", "none", result=True).replaces(None)
        assert not _state("none", "none", result=False).replaces(None)


class TestRepairs:
    def test_an_equal_or_fuller_state_repairs(self) -> None:
        assert _FULL.repairs(_FULL)
        assert _FULL.repairs(_DECIDED)
        assert _DECIDED.repairs(None)

    def test_a_thinner_state_does_not_repair(self) -> None:
        assert not _DECIDED.repairs(_FULL)
        assert not _LOCAL.repairs(_FULL)
