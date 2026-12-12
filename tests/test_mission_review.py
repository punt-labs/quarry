"""Behaviour of :class:`quarry.mission_review.FiledState`."""

from __future__ import annotations

import time

import pytest

from quarry.mission_decisions import RoundDecision, RoundDecisions
from quarry.mission_records import MissionRound
from quarry.mission_review import FiledState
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
_LOCAL = _state("full", "reflection")


class TestLine:
    @pytest.mark.parametrize("state", [_NONE, _DECIDED, _FULL, _LOCAL])
    def test_the_line_reads_back_as_the_same_state(self, state: FiledState) -> None:
        assert FiledState.read(f"{_HEADER}\n{state.line()}\n\nprose\n") == state

    def test_a_line_filed_before_ids_reads_with_no_id(self) -> None:
        old = (
            "Filed state: v1 result=yes review=full source=contract "
            "digest=aaaaaaaaaaaaaaaa"
        )
        state = FiledState.read(f"{_HEADER}\n{old}\n")
        assert state is not None
        assert state.decision_id == "-"

    def test_a_body_without_the_line_has_no_state(self) -> None:
        assert FiledState.read(f"{_HEADER}\n\nWorker verdict: pass\n") is None

    def test_a_line_indented_under_the_header_still_reads(self) -> None:
        body = f"{_HEADER}\n   {_FULL.line()}  \n\nprose\n"
        assert FiledState.read(body) == _FULL

    def test_a_line_moved_off_line_two_is_corruption(self) -> None:
        body = f"{_HEADER}\n\nprose\n{_FULL.line()}\n"
        with pytest.raises(
            FiledState.CorruptError, match="not directly under the header"
        ):
            FiledState.read(body)

    def test_a_second_line_below_the_real_one_is_corruption(self) -> None:
        body = f"{_HEADER}\n{_FULL.line()}\n\n  {_NONE.line()}\n"
        with pytest.raises(
            FiledState.CorruptError, match="not directly under the header"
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
        with pytest.raises(
            FiledState.CorruptError, match="unreadable filed state line"
        ):
            FiledState.read(f"{_HEADER}\n{line}\n")

    def test_a_composed_body_must_carry_the_line(self) -> None:
        with pytest.raises(ValueError, match="no 'Filed state:' line"):
            FiledState.required(f"{_HEADER}\n")


class TestRedaction:
    def test_a_line_with_a_word_redacted_is_that_states_line(self) -> None:
        redacted = _FULL.line().replace("review", "[REDACTED:hostname]")
        assert _FULL.redacts_to(redacted)

    def test_a_line_redacted_from_another_state_is_not(self) -> None:
        redacted = _FULL.line().replace("review=full", "[REDACTED:hostname]=none")
        assert not _FULL.redacts_to(redacted)

    def test_a_line_with_many_placeholders_is_compared_in_bounded_time(self) -> None:
        hostile = "e".join(["[REDACTED:hostname]"] * 60) + "e"
        started = time.perf_counter()
        assert not _FULL.redacts_to(hostile)
        assert time.perf_counter() - started < 0.05

    def test_a_redaction_replaces_a_whole_key_or_value_only(self) -> None:
        line = _FULL.line().replace("source=contract", "source=[REDACTED:hostname]")
        assert _FULL.redacts_to(line)
        partial = _FULL.line().replace("contract", "con[REDACTED:hostname]")
        assert not _FULL.redacts_to(partial)

    def test_a_line_with_no_placeholder_is_not_a_redaction(self) -> None:
        assert not _FULL.redacts_to(_FULL.line())

    def test_the_corrupt_error_keeps_the_line(self) -> None:
        line = _FULL.line().replace("review", "[REDACTED:hostname]")
        with pytest.raises(FiledState.CorruptError) as caught:
            FiledState.read(f"{_HEADER}\n{line}\n")
        assert caught.value.line == line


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
        assert (state.review, state.source) == ("none", "unrecorded")

    def test_a_round_the_contract_never_decided_files_as_decided_not_to(self) -> None:
        decisions = RoundDecisions((RoundDecision(1, "rmh", "pivot"),), recorded=True)
        state = FiledState.of(MissionRound(2, Rounds.result(), None, decisions))
        assert (state.review, state.source) == ("none", "none")

    def test_two_decisions_by_one_author_with_one_recommendation_differ(self) -> None:
        first = RoundDecisions(
            (RoundDecision(1, "rmh", "pivot", decision_id="d-1"),), recorded=True
        )
        second = RoundDecisions(
            (RoundDecision(1, "rmh", "pivot", decision_id="d-2"),), recorded=True
        )
        one = FiledState.of(MissionRound(1, None, None, first))
        other = FiledState.of(MissionRound(1, None, None, second))
        assert one.digest == other.digest
        assert not one.same_decision(other)


class TestPreviousReleaseLine:
    """Bodies filed with the earlier ``Filed review:`` line still have a state."""

    @staticmethod
    def _body(review_line: str, *, result: bool = True) -> str:
        verdict = (
            "Worker verdict (self-assessed): pass, confidence 0.85"
            if result
            else "Worker verdict: none — no result submitted"
        )
        return f"{_HEADER}\n\n{verdict}\n{review_line}\n"

    @pytest.mark.parametrize(
        ("line", "review", "source"),
        [
            ("Filed review: full reflection by claude, continue", "full", "reflection"),
            ("Filed review: decision by rmh, pivot", "decision", "reflection"),
            ("Filed review: none", "none", "unrecorded"),
        ],
    )
    def test_the_review_reads_as_a_local_reflection(
        self, line: str, review: str, source: str
    ) -> None:
        state = FiledState.read(self._body(line))
        assert state is not None
        assert (state.review, state.source, state.digest) == (review, source, "")

    def test_the_result_comes_from_the_verdict_line(self) -> None:
        line = "Filed review: decision by rmh, pivot"
        with_result = FiledState.read(self._body(line))
        without = FiledState.read(self._body(line, result=False))
        assert with_result is not None
        assert without is not None
        assert (with_result.has_result, without.has_result) == (True, False)

    def test_a_body_with_neither_line_and_no_result_has_no_state(self) -> None:
        body = self._body("Evaluator reflection: none", result=False)
        assert FiledState.read(body) is None

    def test_a_body_with_a_result_and_no_review_line_still_holds_the_result(
        self,
    ) -> None:
        state = FiledState.read(self._body("Evaluator reflection: none"))
        assert state is not None
        assert (state.has_result, state.review, state.source) == (
            True,
            "none",
            "unrecorded",
        )
