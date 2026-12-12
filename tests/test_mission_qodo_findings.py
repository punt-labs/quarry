"""Qodo's action_required findings on the mission filing rules, one scenario each."""

from __future__ import annotations

from quarry.mission_decisions import RoundDecisions
from quarry.mission_refile import Disposition, Verdict
from quarry.mission_review import FiledState
from quarry.mission_round_parts import EvaluatorReflection

_A, _B = "a" * 16, "b" * 16


def _state(
    review: str, source: str, *, digest: str = _A, ident: str = "-", result: bool = True
) -> FiledState:
    page = (
        "# Mission m-1 — round 1\n"
        f"Filed state: v1 result={'yes' if result else 'no'} review={review} "
        f"source={source} digest={digest} id={ident}\n"
    )
    return FiledState.required(page)


class TestFilingRules:
    def test_a_legacy_checkout_never_restores_a_reflection_the_contract_rejected(
        self,
    ) -> None:
        """mission_review.py:100: source none (recorded, no decision) outranks local."""
        stored = _state("none", "none")
        composed = _state("full", "reflection")
        verdict = Verdict.between(composed, stored, complete=True)
        assert verdict.disposition is Disposition.KEEP

    def test_a_worker_only_filing_is_repaired_by_a_late_review(self) -> None:
        """mission_refile.py:142: a review none filing has no notes to displace."""
        stored = _state("none", "none")
        composed = _state("decision", "contract", digest=_B)
        verdict = Verdict.between(composed, stored, complete=False)
        assert verdict.disposition is Disposition.WRITE

    def test_a_hostname_redacted_state_line_is_settled(self) -> None:
        """mission_review.py:204: a daemon named ``review`` redacts the line."""
        composed = _state("full", "contract")
        redacted = composed.line().replace("review=full", "[REDACTED:hostname]=full")
        page = f"# Mission m-1 — round 1\n{redacted}\n"
        verdict = Verdict.against(page, composed, complete=True)
        assert verdict.disposition is Disposition.KEEP

    def test_two_decisions_with_one_author_and_recommendation_conflict(self) -> None:
        """mission_review.py:96: the decision id is part of the state."""
        stored = _state("full", "contract", ident="1" * 16)
        composed = _state("full", "contract", ident="2" * 16)
        for complete in (True, False):
            verdict = Verdict.between(composed, stored, complete=complete)
            assert verdict.disposition is Disposition.REFUSE

    def test_a_decision_only_body_never_erases_stored_evaluator_notes(self) -> None:
        """mission_memory.py:304: the same decision, less review, is kept."""
        stored = _state("full", "contract", ident="1" * 16)
        composed = _state("decision", "contract", ident="1" * 16)
        verdict = Verdict.between(composed, stored, complete=True)
        assert verdict.disposition is Disposition.KEEP

    def test_a_decision_only_body_keeps_a_fuller_local_reflection_of_it(self) -> None:
        stored = _state("full", "reflection")
        composed = _state("decision", "contract")
        verdict = Verdict.between(composed, stored, complete=True)
        assert verdict.disposition is Disposition.KEEP


class TestReflectionPairing:
    def test_an_older_reflection_is_not_the_newer_decisions_review(self) -> None:
        """mission_review.py:123: ethos pairs by creation time as well."""
        decision = {
            "id": "i",
            "round": 1,
            "created_at": "2026-09-09T05:50:07Z",
            "author": "rmh",
            "recommendation": "pivot",
        }
        decisions = RoundDecisions.from_contract(
            {"round_decisions": {"version": 1, "entries": [decision]}},
            current_round=2,
        )
        older = EvaluatorReflection.from_mapping(
            {
                "round": 1,
                "author": "rmh",
                "recommendation": "pivot",
                "created_at": "2026-09-09T05:00:00Z",
            }
        )
        assert not decisions.admits(older)
