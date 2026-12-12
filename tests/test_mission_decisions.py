"""Behaviour of :class:`quarry.mission_decisions.RoundDecisions`."""

from __future__ import annotations

import pytest

from quarry.mission_decisions import RoundDecision, RoundDecisions
from quarry.mission_file import TimestampText
from quarry.mission_round_parts import EvaluatorReflection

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
        assert decisions.for_round(2) == RoundDecision(
            2,
            "rmh",
            "continue",
            "0123456789abcdef0123456789abcdef",
            "2026-09-09T05:50:07Z",
        )

    def test_private_fields_beyond_the_decision_are_refused_not_kept(self) -> None:
        entry = {**_ENTRY, "reason": "local prose"}
        with pytest.raises(ValueError, match="unexpected key 'reason'") as raised:
            RoundDecisions.from_contract(
                {"round_decisions": {"version": 1, "entries": [_FIRST, entry]}},
                current_round=2,
            )
        assert "local prose" not in str(raised.value)

    def test_the_current_round_may_be_undecided(self) -> None:
        decisions = RoundDecisions.from_contract(
            {"round_decisions": {"version": 1, "entries": [_FIRST]}}, current_round=2
        )
        assert decisions.for_round(2) is None

    @pytest.mark.parametrize("number", [0, -1])
    def test_a_round_below_one_is_malformed(self, number: int) -> None:
        """Ethos numbers rounds from 1; a zero or negative round is corruption."""
        entry = {**_FIRST, "round": number}
        with pytest.raises(ValueError, match=f"round {number} is below 1"):
            RoundDecisions.from_contract(
                {"round_decisions": {"version": 1, "entries": [entry]}},
                current_round=1,
            )

    @pytest.mark.parametrize("field", ["id", "created_at", "author", "recommendation"])
    @pytest.mark.parametrize(
        ("malformed", "kind"),
        [
            (7, "int"),
            (True, "bool"),
            (["x"], "list"),
            ({"k": "v"}, "dict"),
            (None, "null"),
            (TimestampText("2026-09-09T05:50:07Z"), "unquoted timestamp"),
        ],
    )
    def test_a_non_string_field_is_malformed_not_coerced(
        self, field: str, malformed: object, kind: str
    ) -> None:
        """Ethos takes only a string node; the message names the type, not the value."""
        entry = {**_FIRST, field: malformed}
        with pytest.raises(
            ValueError, match=rf"{field} is not a string \(got {kind}\)"
        ):
            RoundDecisions.from_contract(
                {"round_decisions": {"version": 1, "entries": [entry]}},
                current_round=1,
            )

    @pytest.mark.parametrize("current", [0, -3])
    def test_a_current_round_below_one_is_malformed(self, current: int) -> None:
        with pytest.raises(ValueError, match=f"current_round {current} is below 1"):
            RoundDecisions.from_contract(
                {"round_decisions": {"version": 1, "entries": []}},
                current_round=current,
            )

    @pytest.mark.timeout(5)
    def test_a_huge_current_round_is_rejected_without_walking_it(self) -> None:
        """The history check must cost O(entries), never O(current_round)."""
        with pytest.raises(ValueError, match="current_round 1000000000000 is above"):
            RoundDecisions.from_contract(
                {"round_decisions": {"version": 1, "entries": [_FIRST]}},
                current_round=10**12,
            )

    def test_the_round_limit_is_accepted_and_one_past_it_is_not(self) -> None:
        """At the limit the bound passes and the history check runs; past it, not."""
        limit = RoundDecisions.MAX_ROUNDS
        with pytest.raises(ValueError, match=r"crossed round 1$"):
            RoundDecisions.from_contract(
                {"round_decisions": {"version": 1, "entries": []}},
                current_round=limit,
            )
        with pytest.raises(ValueError, match=f"current_round {limit + 1} is above"):
            RoundDecisions.from_contract(
                {"round_decisions": {"version": 1, "entries": []}},
                current_round=limit + 1,
            )

    def test_a_gap_in_a_long_history_names_the_first_missing_round(self) -> None:
        entries = [{**_FIRST, "round": n} for n in (1, 2, 4)]
        with pytest.raises(ValueError, match="crossed round 3"):
            RoundDecisions.from_contract(
                {"round_decisions": {"version": 1, "entries": entries}},
                current_round=5,
            )


def test_duplicate_round_is_rejected_at_construction() -> None:
    decision = RoundDecision(1, "rmh", "pivot")
    with pytest.raises(ValueError, match="round 1 is decided twice"):
        RoundDecisions((decision, decision), recorded=True)


_AT = "2026-09-09T05:50:07Z"


def _reflection(
    author: str, recommendation: str, created_at: str = _AT
) -> EvaluatorReflection:
    return EvaluatorReflection.from_mapping(
        {
            "round": 1,
            "author": author,
            "recommendation": recommendation,
            "created_at": created_at,
        }
    )


class TestAdmits:
    _DECIDED = RoundDecisions(
        (RoundDecision(1, "rmh", "pivot", created_at=_AT),), recorded=True
    )

    def test_an_older_reflection_for_a_newer_decision_is_refused(self) -> None:
        older = _reflection("rmh", "pivot", "2026-09-08T00:00:00Z")
        assert not self._DECIDED.admits(older)

    def test_a_reflection_without_a_timestamp_is_refused(self) -> None:
        assert not self._DECIDED.admits(_reflection("rmh", "pivot", ""))

    def test_a_matching_reflection_is_admitted(self) -> None:
        assert self._DECIDED.admits(_reflection("rmh", "pivot"))

    @pytest.mark.parametrize(
        ("author", "recommendation"), [("djb", "pivot"), ("rmh", "continue")]
    )
    def test_a_conflicting_reflection_is_refused(
        self, author: str, recommendation: str
    ) -> None:
        assert not self._DECIDED.admits(_reflection(author, recommendation))

    def test_an_undecided_round_admits_no_reflection_under_the_block(self) -> None:
        assert not RoundDecisions((), recorded=True).admits(_reflection("rmh", "pivot"))

    def test_a_legacy_contract_admits_every_reflection(self) -> None:
        assert RoundDecisions.legacy().admits(_reflection("anyone", "continue"))


class TestDecisionsAreValueFreeAndWhole:
    def test_a_version_error_names_the_kind_not_the_value(self) -> None:
        block = {"version": "secret prose", "entries": []}
        with pytest.raises(ValueError, match=r"got str") as raised:
            RoundDecisions.from_contract({"round_decisions": block}, current_round=1)
        assert "secret" not in str(raised.value)

    @pytest.mark.parametrize("field", ["id", "created_at", "author", "recommendation"])
    def test_a_missing_key_is_malformed(self, field: str) -> None:
        """Ethos writes exactly five keys (round_decisions.go:67)."""
        entry = {k: v for k, v in _FIRST.items() if k != field}
        with pytest.raises(ValueError, match=f"has no {field}"):
            RoundDecisions.from_contract(
                {"round_decisions": {"version": 1, "entries": [entry]}},
                current_round=1,
            )


class TestDecisionEntryRules:
    def _read(self, entry: dict[str, object]) -> RoundDecisions:
        return RoundDecisions.from_contract(
            {"round_decisions": {"version": 1, "entries": [entry]}}, current_round=1
        )

    def test_a_sixth_key_is_refused_by_name(self) -> None:
        with pytest.raises(ValueError, match="key 'extra'") as raised:
            self._read({**_FIRST, "extra": "secret-value"})
        assert "secret" not in str(raised.value)

    def test_an_unknown_recommendation_is_refused_without_its_value(self) -> None:
        with pytest.raises(ValueError, match="recommendation is not one of") as raised:
            self._read({**_FIRST, "recommendation": "secret-advice"})
        assert "secret" not in str(raised.value)

    @pytest.mark.parametrize(
        "stamp", ["yesterday", "2026-09-09 05:50:07", "2026-02-30T00:00:00Z"]
    )
    def test_a_created_at_that_is_not_rfc3339_is_refused(self, stamp: str) -> None:
        with pytest.raises(ValueError, match="created_at is not an RFC 3339") as raised:
            self._read({**_FIRST, "created_at": stamp})
        assert stamp not in str(raised.value)
