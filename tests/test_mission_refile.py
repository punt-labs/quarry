"""Behaviour of :class:`quarry.mission_refile.Verdict`."""

from __future__ import annotations

import pytest

from quarry.mission_refile import Disposition, Verdict
from quarry.mission_review import FiledState

_HEADER = "# Mission m-1 — round 1"
_WRITE, _KEEP, _REFUSE = Disposition.WRITE, Disposition.KEEP, Disposition.REFUSE


def _state(
    review: str,
    source: str,
    *,
    result: bool = True,
    who: str = "a",
) -> FiledState:
    digest = "" if who == "" else who * 16
    if digest:
        line = (
            f"Filed state: v1 result={'yes' if result else 'no'} "
            f"review={review} source={source} digest={digest}"
        )
        return FiledState.required(f"{_HEADER}\n{line}\n")
    kinds = {"full": "full reflection", "decision": "decision"}
    review_line = (
        "Filed review: none"
        if review == "none"
        else f"Filed review: {kinds[review]} by a, b"
    )
    verdict = (
        "Worker verdict (self-assessed): pass" if result else "Worker verdict: none"
    )
    state = FiledState.read(f"{_HEADER}\n\n{verdict}\n{review_line}\n")
    assert state is not None
    return state


def _verdict(
    composed: FiledState, stored: FiledState | None, *, complete: bool = True
) -> Verdict:
    return Verdict.between(composed, stored, complete=complete)


_NONE = _state("none", "none")
_DECIDED = _state("decision", "contract")
_FULL = _state("full", "contract")
_LOCAL = _state("full", "reflection")
_LEGACY_FULL = _state("full", "reflection", who="")


class TestFullness:
    def test_the_same_state_is_kept(self) -> None:
        for state in (_NONE, _DECIDED, _FULL, _LOCAL):
            assert _verdict(state, state).disposition is _KEEP

    def test_a_fuller_review_replaces_a_thinner_one(self) -> None:
        assert _verdict(_FULL, _DECIDED).disposition is _WRITE
        assert _verdict(_DECIDED, _FULL).disposition is _KEEP

    def test_a_result_outranks_a_fuller_review_without_one(self) -> None:
        thin_with_result = _state("decision", "contract")
        full_no_result = _state("full", "contract", result=False)
        assert _verdict(thin_with_result, full_no_result).disposition is _WRITE
        assert _verdict(full_no_result, thin_with_result).disposition is _KEEP


class TestAuthority:
    def test_no_review_never_replaces_a_review(self) -> None:
        richer = _state("none", "none", result=True)
        assert (
            _verdict(richer, _state("decision", "contract", result=False)).disposition
            is _KEEP
        )
        assert _verdict(_NONE, _LOCAL).disposition is _KEEP

    def test_a_local_reflection_never_replaces_the_contract(self) -> None:
        assert _verdict(_LOCAL, _DECIDED).disposition is _KEEP
        assert (
            _verdict(_LOCAL, _state("decision", "contract", who="b")).disposition
            is _KEEP
        )

    def test_two_contract_decisions_never_overwrite_each_other(self) -> None:
        verdict = _verdict(_DECIDED, _state("decision", "contract", who="b"))
        assert verdict.disposition is _REFUSE
        assert "pull the latest contract" in verdict.reason
        assert "--force" in verdict.reason

    def test_the_first_local_reflection_stays(self) -> None:
        other = _state("full", "reflection", who="b")
        assert _verdict(other, _LOCAL).disposition is _KEEP
        assert _verdict(_LOCAL, other).disposition is _KEEP

    def test_a_fuller_local_reflection_replaces_a_thinner_one(self) -> None:
        thin = _state("decision", "reflection", who="b")
        assert _verdict(_LOCAL, thin).disposition is _WRITE


class TestContractOverrulesLocal:
    def test_a_contract_decision_overrules_a_reflection_it_does_not_record(
        self,
    ) -> None:
        overruling = _state("decision", "contract", who="b")
        assert _verdict(overruling, _LOCAL).disposition is _WRITE

    def test_a_contract_decision_with_less_result_is_an_error(self) -> None:
        resultless = _state("decision", "contract", result=False, who="b")
        verdict = _verdict(resultless, _LOCAL)
        assert verdict.disposition is _REFUSE
        assert "lacks the worker result" in verdict.reason

    def test_the_same_decision_never_trades_prose_for_less(self) -> None:
        same = _state("decision", "contract")
        assert _verdict(same, _LOCAL).disposition is _KEEP

    def test_a_contract_body_without_a_result_keeps_a_stored_result(self) -> None:
        resultless = _state("decision", "contract", result=False)
        assert _verdict(resultless, _DECIDED).disposition is _KEEP


class TestPreviousReleaseFilings:
    def test_a_bare_body_is_replaced_by_the_fullest_review(self) -> None:
        assert _verdict(_LOCAL, None).disposition is _WRITE

    def test_a_bare_body_is_replaced_by_a_contract_decision(self) -> None:
        assert _verdict(_DECIDED, None).disposition is _WRITE

    def test_a_bare_body_is_not_replaced_by_a_result_alone(self) -> None:
        assert _verdict(_state("none", "none"), None).disposition is _KEEP

    def test_a_legacy_full_reflection_is_not_replaced_by_a_decision_only_one(
        self,
    ) -> None:
        decision_only = _state("decision", "reflection", who="b")
        assert _verdict(decision_only, _LEGACY_FULL).disposition is _KEEP

    def test_a_legacy_full_reflection_is_replaced_by_a_contract_decision(self) -> None:
        assert _verdict(_DECIDED, _LEGACY_FULL).disposition is _WRITE

    def test_a_contract_decision_without_a_result_does_not_replace_legacy(self) -> None:
        resultless = _state("decision", "contract", result=False)
        verdict = _verdict(resultless, _LEGACY_FULL)
        assert verdict.disposition is _REFUSE


_UNRECORDED = _state("none", "unrecorded")
_LOCAL_PLAIN = _state("full", "reflection", who="c")


class TestRecordedDecisionsOutrankLocalOnes:
    """A filing from a checkout that predates decisions never beats a recorded one."""

    def test_a_local_reflection_does_not_replace_a_never_reviewed_filing(self) -> None:
        assert _verdict(_LOCAL_PLAIN, _NONE).disposition is _KEEP

    def test_a_local_reflection_does_not_replace_a_contract_decision(self) -> None:
        assert _verdict(_LOCAL_PLAIN, _DECIDED).disposition is _KEEP

    def test_a_local_reflection_replaces_an_unrecorded_never_reviewed_filing(
        self,
    ) -> None:
        assert _verdict(_LOCAL_PLAIN, _UNRECORDED).disposition is _WRITE

    def test_a_never_reviewed_body_without_recorded_decisions_is_kept(self) -> None:
        assert _verdict(_UNRECORDED, _NONE).disposition is _KEEP

    def test_force_is_the_only_way_through(self) -> None:
        assert _verdict(_LOCAL_PLAIN, _NONE, complete=False).disposition is _REFUSE


class TestNeverReplacesMoreWithLess:
    def test_a_contract_decision_for_the_same_review_keeps_a_fuller_reflection(
        self,
    ) -> None:
        assert _verdict(_DECIDED, _LOCAL).disposition is _KEEP


class TestNeverDropsAStoredResult:
    def test_a_review_without_a_result_does_not_replace_a_bare_worker_report(
        self,
    ) -> None:
        stored = FiledState.read(f"{_HEADER}\n\nWorker verdict (self-assessed): pass\n")
        assert stored is not None
        resultless = _state("full", "reflection", result=False)
        assert _verdict(resultless, stored).disposition is _KEEP


class TestPartlyIndexed:
    def test_an_equal_or_fuller_state_repairs(self) -> None:
        assert _verdict(_FULL, _FULL, complete=False).disposition is _WRITE
        assert _verdict(_FULL, _DECIDED, complete=False).disposition is _WRITE
        assert _verdict(_DECIDED, None, complete=False).disposition is _WRITE

    @pytest.mark.parametrize(
        "composed", [_DECIDED, _LOCAL, _NONE], ids=["thinner", "local", "none"]
    )
    def test_a_thinner_or_weaker_state_is_an_error(self, composed: FiledState) -> None:
        verdict = _verdict(composed, _FULL, complete=False)
        assert verdict.disposition is _REFUSE
        assert "partly indexed" in verdict.reason

    def test_a_different_review_of_the_same_kind_does_not_overwrite(self) -> None:
        other = _state("full", "reflection", who="b")
        verdict = _verdict(other, _LOCAL, complete=False)
        assert verdict.disposition is _REFUSE
        assert "--force" in verdict.reason

    def test_a_worker_only_filing_is_repaired_by_a_body_that_adds_a_decision(
        self,
    ) -> None:
        decided = _state("decision", "contract", who="b")
        assert _verdict(decided, _NONE, complete=False).disposition is _WRITE

    def test_a_worker_only_unrecorded_filing_is_repaired_by_a_reflection(
        self,
    ) -> None:
        assert _verdict(_LOCAL_PLAIN, _UNRECORDED, complete=False).disposition is _WRITE

    def test_the_same_review_still_repairs(self) -> None:
        assert _verdict(_LOCAL, _LOCAL, complete=False).disposition is _WRITE

    def test_a_contract_conflict_stays_a_conflict(self) -> None:
        other = _state("full", "contract", who="b")
        verdict = _verdict(other, _FULL, complete=False)
        assert verdict.disposition is _REFUSE
        assert "pull the latest contract" in verdict.reason


class TestLostFirstPage:
    def test_the_owner_cannot_be_verified(self) -> None:
        verdict = Verdict.lost_first_page()
        assert verdict.disposition is _REFUSE
        assert verdict.reason == (
            "first page not indexed yet; owner cannot be verified; "
            "rerun later or use --force"
        )
