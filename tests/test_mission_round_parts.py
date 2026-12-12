"""Behaviour of the ``results.yaml`` / ``reflections.yaml`` entry parsers."""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

import pytest

from quarry.mission_file import MissionFile
from quarry.mission_round_parts import EvaluatorReflection, RoundEntry, WorkerResult
from quarry.path_guard import FOLLOW_SYMLINKS

if TYPE_CHECKING:
    from pathlib import Path


class TestRoundEntry:
    """The readers both halves share: each degrades to a default, only round raises."""

    def test_text_stringifies_scalars_and_blanks_none(self) -> None:
        assert RoundEntry.text({"k": "v"}, "k") == "v"
        assert RoundEntry.text({"k": 7}, "k") == "7"
        assert RoundEntry.text({"k": None}, "k") == ""
        assert RoundEntry.text({}, "k") == ""

    def test_number_rejects_bool_and_non_numeric(self) -> None:
        assert RoundEntry.number({"c": 0.85}, "c") == 0.85
        assert RoundEntry.number({"c": 1}, "c") == 1.0
        assert RoundEntry.number({"c": True}, "c") == 0.0
        assert RoundEntry.number({"c": "high"}, "c") == 0.0

    def test_strings_coerces_items_and_reads_absence_as_empty(self) -> None:
        assert RoundEntry.strings({"s": ["a", 2]}, "s", "f.yaml") == ("a", "2")
        assert RoundEntry.strings({}, "s", "f.yaml") == ()
        assert RoundEntry.strings({"s": None}, "s", "f.yaml") == ()

    @pytest.mark.parametrize(
        ("value", "kind"),
        [("oops", "str"), (7, "int"), ({"a": 1}, "dict"), ([["x"]], "list")],
    )
    def test_strings_refuses_what_ethos_cannot_decode(
        self, value: object, kind: str
    ) -> None:
        with pytest.raises(ValueError, match=rf"s .*\(got {kind}\)"):
            RoundEntry.strings({"s": value}, "s", "f.yaml")

    def test_a_round_error_names_the_kind_not_the_value(self) -> None:
        with pytest.raises(ValueError, match=r"got str") as raised:
            RoundEntry.round_number({"round": "secret prose here"})
        assert "secret" not in str(raised.value)

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (True, True),
            (False, False),
            ("yes", True),
            ("on", True),
            ("Y", True),
            ("no", False),
            ("OFF", False),
            (None, False),
        ],
    )
    def test_flag_reads_booleans_as_yaml_v3_does(
        self, value: object, *, expected: bool
    ) -> None:
        assert RoundEntry.flag({"c": value}, "c", "f.yaml") is expected

    def test_flag_absent_is_false(self) -> None:
        assert RoundEntry.flag({}, "c", "f.yaml") is False

    @pytest.mark.parametrize(
        ("value", "kind"), [(1, "int"), ("true", "str"), (["x"], "list")]
    )
    def test_flag_refuses_the_rest_by_kind(self, value: object, kind: str) -> None:
        with pytest.raises(ValueError, match=rf"c is not a bool \(got {kind}\)"):
            RoundEntry.flag({"c": value}, "c", "f.yaml")

    def test_is_a_stateless_namespace(self) -> None:
        assert RoundEntry.__slots__ == ()


class TestWorkerResult:
    def test_parses_the_real_shape(self) -> None:
        result = WorkerResult.from_mapping(
            {
                "mission": "m-1",
                "round": 1,
                "author": "gvr",
                "verdict": "pass",
                "confidence": 0.85,
                "open_questions": ["keep the addition?"],
                "prose": "Design complete.\n",
            }
        )
        assert result.round == 1
        assert result.author == "gvr"
        assert result.verdict == "pass"
        assert result.confidence == 0.85
        assert result.open_questions == ("keep the addition?",)
        assert result.prose == "Design complete."

    def test_missing_optional_fields_read_as_empty(self) -> None:
        result = WorkerResult.from_mapping({"round": 2})
        assert result.verdict == ""
        assert result.confidence == 0.0
        assert result.open_questions == ()
        assert result.prose == ""

    @pytest.mark.parametrize("bad", ["1", 1.5, None, True])
    def test_non_integer_round_is_rejected(self, bad: object) -> None:
        with pytest.raises(ValueError, match="round must be an integer"):
            WorkerResult.from_mapping({"round": bad})

    @pytest.mark.parametrize("number", [0, -1])
    def test_a_round_below_one_is_rejected(self, number: int) -> None:
        with pytest.raises(ValueError, match=f"round {number} is below 1"):
            WorkerResult.from_mapping({"round": number})

    def test_a_non_list_open_questions_is_refused(self) -> None:
        with pytest.raises(ValueError, match=r"open_questions is not a list"):
            WorkerResult.from_mapping({"round": 1, "open_questions": "x"})


class TestEvaluatorReflection:
    def test_parses_the_real_shape(self) -> None:
        reflection = EvaluatorReflection.from_mapping(
            {
                "round": 1,
                "author": "claude",
                "converging": True,
                "signals": ["evaluator djb: REJECT", "major — aborts"],
                "recommendation": "continue",
                "reason": "  stands  ",
            }
        )
        assert reflection.converging is True
        assert reflection.signals == ("evaluator djb: REJECT", "major — aborts")
        assert reflection.recommendation == "continue"
        assert reflection.reason == "stands"

    def test_non_integer_round_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="round must be an integer"):
            EvaluatorReflection.from_mapping({"round": "one"})

    @pytest.mark.parametrize("number", [0, -1])
    def test_a_round_below_one_is_rejected(self, number: int) -> None:
        with pytest.raises(ValueError, match=f"round {number} is below 1"):
            EvaluatorReflection.from_mapping({"round": number})


class TestReflectionAsWritten:
    _BASE: ClassVar[dict[str, object]] = {
        "round": 1,
        "author": "rmh",
        "recommendation": "continue",
        "signals": ["s"],
    }

    def test_reason_and_signals_keep_their_text(self, tmp_path: Path) -> None:
        text = (
            "- round: 1\n  author: rmh\n  recommendation: continue\n"
            "  reason: 0x10\n  signals: [0x10, ~, 1_000]\n"
        )
        path = tmp_path / "reflections.yaml"
        path.write_text(text)
        (entry,) = MissionFile(path, FOLLOW_SYMLINKS).entries("reflections")
        parsed = EvaluatorReflection.from_mapping(entry)
        assert parsed.reason == "0x10"
        assert parsed.signals == ("0x10", "", "1_000")

    @pytest.mark.parametrize("field", ["author", "recommendation"])
    @pytest.mark.parametrize("blank", ["", "  "])
    def test_a_blank_author_or_recommendation_is_refused(
        self, field: str, blank: str
    ) -> None:
        with pytest.raises(ValueError, match=f"{field} is blank"):
            EvaluatorReflection.from_mapping({**self._BASE, field: blank})

    def test_a_reason_collection_is_refused_by_kind(self) -> None:
        with pytest.raises(ValueError, match=r"got list") as raised:
            EvaluatorReflection.from_mapping({**self._BASE, "reason": ["secret"]})
        assert "secret" not in str(raised.value)
