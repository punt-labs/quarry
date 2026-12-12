"""Behaviour of :class:`quarry.mission_decisions.RoundDecisions`."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from quarry.mission_decisions import RoundDecision, RoundDecisions
from quarry.mission_file import MissionFile, TimestampText
from quarry.mission_refusal import MissionRefusalError
from quarry.mission_round_parts import EvaluatorReflection
from quarry.path_guard import FOLLOW_SYMLINKS

if TYPE_CHECKING:
    from pathlib import Path

_ENTRY: dict[str, object] = {
    "id": "0123456789abcdef0123456789abcdef",
    "round": 2,
    "created_at": "2026-09-09T05:50:07Z",
    "author": "rmh",
    "recommendation": "continue",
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

    def test_entry_is_indexed_by_round(self) -> None:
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
        with pytest.raises(ValueError, match="has an unexpected key") as raised:
            RoundDecisions.from_contract(
                {"round_decisions": {"version": 1, "entries": [_FIRST, entry]}},
                current_round=2,
            )
        assert "local prose" not in str(raised.value)
        assert "reason" not in str(raised.value)

    def test_the_current_round_may_be_undecided(self) -> None:
        decisions = RoundDecisions.from_contract(
            {"round_decisions": {"version": 1, "entries": [_FIRST]}}, current_round=2
        )
        assert decisions.for_round(2) is None

    @pytest.mark.parametrize("number", [0, -1])
    def test_a_round_below_one_is_malformed(self, number: int) -> None:
        """Ethos numbers rounds from 1; a zero or negative round is corruption."""
        entry = {**_FIRST, "round": number}
        with pytest.raises(ValueError, match="round is below 1"):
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
        with pytest.raises(ValueError, match="current_round is below 1"):
            RoundDecisions.from_contract(
                {"round_decisions": {"version": 1, "entries": []}},
                current_round=current,
            )

    @pytest.mark.timeout(5)
    def test_a_huge_current_round_is_rejected_without_walking_it(self) -> None:
        """The history check must cost O(entries), never O(current_round)."""
        with pytest.raises(ValueError, match="current_round is above"):
            RoundDecisions.from_contract(
                {"round_decisions": {"version": 1, "entries": [_FIRST]}},
                current_round=10**12,
            )

    def test_the_round_limit_is_accepted_and_one_past_it_is_not(self) -> None:
        """At the limit the bound passes and the history check runs; past it, not."""
        limit = RoundDecisions.MAX_ROUNDS
        with pytest.raises(ValueError, match=r"a crossed round$"):
            RoundDecisions.from_contract(
                {"round_decisions": {"version": 1, "entries": []}},
                current_round=limit,
            )
        with pytest.raises(ValueError, match="current_round is above"):
            RoundDecisions.from_contract(
                {"round_decisions": {"version": 1, "entries": []}},
                current_round=limit + 1,
            )

    def test_a_gap_in_a_long_history_names_the_first_missing_round(self) -> None:
        entries = [{**_FIRST, "round": n} for n in (1, 2, 4)]
        with pytest.raises(ValueError, match="a crossed round"):
            RoundDecisions.from_contract(
                {"round_decisions": {"version": 1, "entries": entries}},
                current_round=5,
            )


def test_duplicate_round_is_rejected_at_construction() -> None:
    decision = RoundDecision(1, "rmh", "pivot")
    with pytest.raises(ValueError, match="a round decided twice"):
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

    def test_a_sixth_key_is_refused(self) -> None:
        with pytest.raises(ValueError, match="has an unexpected key") as raised:
            self._read({**_FIRST, "extra": "secret-value"})
        assert "secret" not in str(raised.value)

    def test_a_sixth_key_name_is_not_in_the_error(self) -> None:
        with pytest.raises(ValueError, match="has an unexpected key") as raised:
            self._read({**_FIRST, "private-note": "x"})
        assert "private-note" not in str(raised.value)

    def test_an_unknown_recommendation_is_refused_without_its_value(self) -> None:
        with pytest.raises(ValueError, match="recommendation is not one of") as raised:
            self._read({**_FIRST, "recommendation": "secret-advice"})
        assert "secret" not in str(raised.value)

    @pytest.mark.parametrize(
        "stamp",
        [
            "yesterday",
            "2026-09-09 05:50:07",
            "2026-02-30T00:00:00Z",
            " 2026-09-09T05:50:07Z",
            "2026-09-09T05:50:07Z ",
        ],
    )
    def test_a_created_at_that_is_not_rfc3339_is_refused(self, stamp: str) -> None:
        with pytest.raises(ValueError, match="created_at is not an RFC 3339") as raised:
            self._read({**_FIRST, "created_at": stamp})
        assert stamp not in str(raised.value)


_BLOCK = "round_decisions:\n  version: {version}\n  entries:\n{entries}"
_WRITTEN_ENTRY = (
    "    - id: '0123456789abcdef0123456789abcdef'\n"
    "      round: 1\n"
    "      created_at: '2026-09-09T05:50:07Z'\n"
    "      author: rmh\n"
    "      recommendation: pivot\n"
)


def _from_text(tmp_path: Path, text: str) -> RoundDecisions:
    path = tmp_path / "contract.yaml"
    path.write_text(text)
    contract = MissionFile(path, FOLLOW_SYMLINKS).mapping()
    return RoundDecisions.from_contract(contract, current_round=2)


class TestPaddedFieldsAreRefused:
    """Ethos checks a decision's recommendation and created_at unmodified."""

    @pytest.mark.parametrize("field", ["recommendation", "created_at"])
    def test_a_padded_field_is_refused(self, tmp_path: Path, field: str) -> None:
        entry = _WRITTEN_ENTRY.replace(
            "recommendation: pivot" if field == "recommendation" else "05:50:07Z",
            "recommendation: ' pivot'" if field == "recommendation" else "05:50:07Z ",
        )
        with pytest.raises(ValueError, match=field):
            _from_text(tmp_path, _BLOCK.format(version="1", entries=entry))

    @pytest.mark.parametrize(
        "stamp", ["2026-09-09T05:50:07,5Z", "0000-01-01T00:00:00Z"]
    )
    def test_an_unquoted_go_timestamp_is_not_a_string(
        self, tmp_path: Path, stamp: str
    ) -> None:
        """yaml.v3 tags it !!timestamp, which round_decisions.go:118 refuses."""
        entry = _WRITTEN_ENTRY.replace("'2026-09-09T05:50:07Z'", stamp)
        with pytest.raises(ValueError, match="created_at is not a string"):
            _from_text(tmp_path, _BLOCK.format(version="1", entries=entry))


class TestDecisionsAsWritten:
    """Ethos counts the keys written in the entry node, not the merged fields."""

    def test_a_correctly_written_block_is_read(self, tmp_path: Path) -> None:
        text = _BLOCK.format(version="1", entries=_WRITTEN_ENTRY)
        assert _from_text(tmp_path, text).rounds() == {1}

    def test_an_entry_that_is_only_a_merge_key_is_refused(self, tmp_path: Path) -> None:
        """Entry nodes carry exactly ten nodes (round_decisions.go:107)."""
        text = (
            "anchor: &a {id: '0123456789abcdef0123456789abcdef', round: 1,"
            " created_at: '2026-09-09T05:50:07Z', author: rmh,"
            " recommendation: pivot}\n"
            + _BLOCK.format(version="1", entries="    - <<: *a\n")
        )
        with pytest.raises(ValueError, match="has an unexpected key"):
            _from_text(tmp_path, text)

    @pytest.mark.parametrize("written", ["0X1", "0x1", "01", "+1", "1_"])
    def test_a_version_not_written_as_one_is_refused(
        self, tmp_path: Path, written: str
    ) -> None:
        """Ethos requires the scalar text ``1`` (round_decisions.go:116)."""
        text = _BLOCK.format(version=written, entries=_WRITTEN_ENTRY)
        with pytest.raises(ValueError, match="version must be 1") as raised:
            _from_text(tmp_path, text)
        assert written not in str(raised.value)


_HUGE = "0x" + "f" * 6000


class TestRefusalsCarryNoFileNumbers:
    """A number read from the file never reaches a refusal message."""

    def _contract(self, rounds: list[int], current_round: int) -> dict[str, object]:
        entries = [{**_ENTRY, "round": number} for number in rounds]
        return {"round_decisions": {"version": 1, "entries": entries}}

    @pytest.mark.parametrize("value", [123456789, -987654321])
    def test_current_round_out_of_range(self, value: int) -> None:
        with pytest.raises(MissionRefusalError) as raised:
            RoundDecisions.checked_current_round(value)
        assert str(abs(value)) not in str(raised.value)

    def test_a_round_decided_twice(self) -> None:
        contract = self._contract([424242, 424242], 2)
        with pytest.raises(MissionRefusalError, match="decided twice") as raised:
            RoundDecisions.from_contract(contract, current_round=2)
        assert "424242" not in str(raised.value)

    def test_a_round_below_one(self) -> None:
        contract = self._contract([-424242], 1)
        with pytest.raises(MissionRefusalError) as raised:
            RoundDecisions.from_contract(contract, current_round=1)
        assert "424242" not in str(raised.value)

    def test_a_round_past_current_round(self) -> None:
        contract = self._contract([1, 424242], 2)
        with pytest.raises(MissionRefusalError) as raised:
            RoundDecisions.from_contract(contract, current_round=2)
        assert "424242" not in str(raised.value)

    def test_a_missing_crossed_round(self) -> None:
        contract = self._contract([1], 5)
        with pytest.raises(MissionRefusalError, match="crossed round") as raised:
            RoundDecisions.from_contract(contract, current_round=5)
        assert not any(c.isdigit() for c in str(raised.value).replace("contract", ""))

    def test_a_current_round_beyond_str_of_int_is_still_a_refusal(self) -> None:
        with pytest.raises(MissionRefusalError):
            RoundDecisions.checked_current_round(int("f" * 6000, 16))

    def test_a_version_beyond_str_of_int_is_still_a_refusal(
        self, tmp_path: Path
    ) -> None:
        text = _BLOCK.format(version=_HUGE, entries=_WRITTEN_ENTRY)
        with pytest.raises(MissionRefusalError, match="version must be"):
            _from_text(tmp_path, text)


class TestRoundErrorsNameTheirFile:
    def test_an_inline_decision_round_below_one(self, tmp_path: Path) -> None:
        entry = _WRITTEN_ENTRY.replace("round: 1", "round: 0")
        with pytest.raises(
            MissionRefusalError, match=r"contract\.yaml: round_decisions entry 0: round"
        ):
            _from_text(tmp_path, _BLOCK.format(version="1", entries=entry))

    def test_a_reflection_round_below_one(self) -> None:
        mapping = {"round": 0, "author": "a", "converging": True, "signals": ["s"]}
        with pytest.raises(MissionRefusalError, match=r"reflections\.yaml: round"):
            EvaluatorReflection.from_mapping({**mapping, "recommendation": "stop"})


class TestMergedBlockIsRefused:
    """Go reads the block's literal key nodes only (round_decisions.go:101)."""

    def test_a_block_whose_version_is_merged_in(self, tmp_path: Path) -> None:
        text = "round_decisions:\n  <<: {version: 1}\n  entries:\n" + _WRITTEN_ENTRY
        with pytest.raises(MissionRefusalError, match="merge"):
            _from_text(tmp_path, text)


class TestTwoSpaceTimestampAuthor:
    def test_an_author_that_go_reads_as_a_timestamp_is_refused(
        self, tmp_path: Path
    ) -> None:
        entry = _WRITTEN_ENTRY.replace("author: rmh", "author: 2026-01-01  10:00:00")
        with pytest.raises(MissionRefusalError, match="author is not a string"):
            _from_text(tmp_path, _BLOCK.format(version="1", entries=entry))


class TestMergeIntoTheBlock:
    """Ethos accepts a merge that adds only the block's own keys."""

    _HEAD = "round_decisions:\n  version: 1\n  entries:\n" + _WRITTEN_ENTRY

    @pytest.mark.parametrize("operand", ["{}", "{version: 1}", "{entries: []}", "[]"])
    def test_an_operand_of_the_blocks_own_keys_is_accepted(
        self, tmp_path: Path, operand: str
    ) -> None:
        decisions = _from_text(tmp_path, self._HEAD + f"  <<: {operand}\n")
        assert decisions.rounds() == {1}

    @pytest.mark.parametrize(
        "operand", ["{x: 1}", "[{version: 1}, {x: 1}]", "5", "[5]", "{<<: {}}"]
    )
    def test_any_other_operand_is_refused(self, tmp_path: Path, operand: str) -> None:
        with pytest.raises(MissionRefusalError, match=r"from a merge|constructed"):
            _from_text(tmp_path, self._HEAD + f"  <<: {operand}\n")

    def test_a_field_that_exists_only_through_the_merge_is_refused(
        self, tmp_path: Path
    ) -> None:
        text = "round_decisions:\n  <<: {version: 1}\n  entries: []\n"
        with pytest.raises(MissionRefusalError, match="from a merge"):
            _from_text(tmp_path, text)

    def test_a_merge_key_spelled_with_its_tag_is_still_a_merge(
        self, tmp_path: Path
    ) -> None:
        text = "round_decisions:\n  version: 1\n  !!merge <<: {x: 1}\n  entries: []\n"
        with pytest.raises(MissionRefusalError, match="from a merge"):
            _from_text(tmp_path, text)


class TestIntegerAuthorsAreNotStrings:
    """Ethos wants a string node for a decision's author."""

    def test_an_int_node_author_is_refused(self, tmp_path: Path) -> None:
        entry = _WRITTEN_ENTRY.replace("author: rmh", "author: !!int 08")
        with pytest.raises(MissionRefusalError, match="author is not a string"):
            _from_text(tmp_path, _BLOCK.format(version="1", entries=entry))

    def test_a_5000_digit_author_is_a_string_as_yaml_v3_resolves_it(
        self, tmp_path: Path
    ) -> None:
        entry = _WRITTEN_ENTRY.replace("author: rmh", f"author: {'7' * 5000}")
        _from_text(tmp_path, _BLOCK.format(version="1", entries=entry))

    def test_a_400_digit_author_is_a_string_to_yaml_v3(self, tmp_path: Path) -> None:
        entry = _WRITTEN_ENTRY.replace("author: rmh", f"author: {'7' * 400}")
        _from_text(tmp_path, _BLOCK.format(version="1", entries=entry))

    def test_a_25_digit_author_is_a_float_node_and_refused(
        self, tmp_path: Path
    ) -> None:
        entry = _WRITTEN_ENTRY.replace("author: rmh", f"author: {'7' * 25}")
        with pytest.raises(MissionRefusalError, match="author is not a string"):
            _from_text(tmp_path, _BLOCK.format(version="1", entries=entry))
