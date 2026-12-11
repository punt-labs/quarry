"""Behaviour of :class:`quarry.mission_decisions.RoundDecisions`."""

from __future__ import annotations

import pytest

from quarry.mission_decisions import RoundDecision, RoundDecisions

_ENTRY: dict[str, object] = {
    "id": "0123456789abcdef0123456789abcdef",
    "round": 2,
    "created_at": "2026-09-09T05:50:07Z",
    "author": "rmh",
    "recommendation": "  continue  ",
}
_FIRST: dict[str, object] = {**_ENTRY, "round": 1, "recommendation": "pivot"}


class TestFromContract:
    def test_absent_block_is_legacy_not_empty(self) -> None:
        decisions = RoundDecisions.from_contract({"mission_id": "m"}, current_round=5)
        assert not decisions.recorded
        assert decisions.rounds() == set()

    def test_empty_entries_is_recorded_authority(self) -> None:
        decisions = RoundDecisions.from_contract(
            {"round_decisions": {"version": 1, "entries": []}}, current_round=1
        )
        assert decisions.recorded
        assert decisions.for_round(1) is None

    def test_entry_is_indexed_by_round_and_trimmed(self) -> None:
        decisions = RoundDecisions.from_contract(
            {"round_decisions": {"version": 1, "entries": [_FIRST, _ENTRY]}},
            current_round=2,
        )
        assert decisions.rounds() == {1, 2}
        assert decisions.for_round(2) == RoundDecision(2, "rmh", "continue")

    def test_private_fields_beyond_the_decision_are_not_kept(self) -> None:
        entry = {**_ENTRY, "reason": "local prose"}
        decision = RoundDecisions.from_contract(
            {"round_decisions": {"version": 1, "entries": [_FIRST, entry]}},
            current_round=2,
        ).for_round(2)
        assert decision is not None
        assert "local prose" not in repr(decision)

    def test_the_current_round_may_be_undecided(self) -> None:
        decisions = RoundDecisions.from_contract(
            {"round_decisions": {"version": 1, "entries": [_FIRST]}}, current_round=2
        )
        assert decisions.for_round(2) is None


def test_duplicate_round_is_rejected_at_construction() -> None:
    decision = RoundDecision(1, "rmh", "pivot")
    with pytest.raises(ValueError, match="round 1 is decided twice"):
        RoundDecisions((decision, decision), recorded=True)
