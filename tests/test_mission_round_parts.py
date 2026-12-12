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

    def test_confidence_reads_numbers_and_absence(self) -> None:
        assert RoundEntry.confidence({"c": 0.85}, "c", "f.yaml") == 0.85
        assert RoundEntry.confidence({"c": 1}, "c", "f.yaml") == 1.0
        assert RoundEntry.confidence({"c": None}, "c", "f.yaml") == 0.0
        assert RoundEntry.confidence({}, "c", "f.yaml") == 0.0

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
        result = WorkerResult.from_mapping(
            {"round": 2, "author": "gvr", "verdict": "pass"}
        )
        assert result.verdict == "pass"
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
            WorkerResult.from_mapping(
                {"round": 1, "author": "a", "verdict": "pass", "open_questions": "x"}
            )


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


class TestReflectionRules:
    _BASE: ClassVar[dict[str, object]] = {
        "round": 1,
        "author": "rmh",
        "recommendation": "continue",
        "signals": ["s"],
    }

    def test_an_unknown_recommendation_is_refused(self) -> None:
        with pytest.raises(ValueError, match="recommendation is not one of") as raised:
            EvaluatorReflection.from_mapping({**self._BASE, "recommendation": "secret"})
        assert "secret" not in str(raised.value)

    def test_a_created_at_that_is_not_rfc3339_is_refused(self) -> None:
        with pytest.raises(ValueError, match="created_at is not an RFC 3339"):
            EvaluatorReflection.from_mapping({**self._BASE, "created_at": "soon"})

    def test_an_absent_created_at_is_allowed(self) -> None:
        assert EvaluatorReflection.from_mapping(self._BASE).created_at == ""


class TestWorkerResultTypes:
    _BASE: ClassVar[dict[str, object]] = {
        "round": 1,
        "author": "gvr",
        "verdict": "pass",
    }

    @pytest.mark.parametrize("field", ["author", "verdict", "prose"])
    @pytest.mark.parametrize("value", [["secret"], {"secret": 1}])
    def test_a_collection_in_a_text_field_is_refused_by_kind(
        self, field: str, value: object
    ) -> None:
        with pytest.raises(ValueError, match=rf"{field} is not a string") as raised:
            WorkerResult.from_mapping({**self._BASE, field: value})
        assert "secret" not in str(raised.value)

    @pytest.mark.parametrize("value", ["high", True, ["x"], float("nan"), 1.5, -0.1])
    def test_a_confidence_outside_what_ethos_accepts_is_refused(
        self, value: object
    ) -> None:
        with pytest.raises(ValueError, match="confidence"):
            WorkerResult.from_mapping({**self._BASE, "confidence": value})

    def test_an_integer_confidence_is_a_number(self) -> None:
        assert (
            WorkerResult.from_mapping({**self._BASE, "confidence": 1}).confidence == 1.0
        )

    @pytest.mark.parametrize("field", ["author", "verdict"])
    def test_a_blank_required_field_is_refused(self, field: str) -> None:
        with pytest.raises(ValueError, match=f"{field} is blank"):
            WorkerResult.from_mapping({**self._BASE, field: ""})

    def test_a_verdict_outside_the_enum_is_refused(self) -> None:
        with pytest.raises(ValueError, match="verdict is not one of"):
            WorkerResult.from_mapping({**self._BASE, "verdict": "maybe"})


class TestConfidenceBeyondFloat:
    def test_an_int_too_large_for_a_float_is_out_of_range_not_a_crash(self) -> None:
        with pytest.raises(ValueError, match="c is outside 0 to 1"):
            RoundEntry.confidence({"c": 16**300}, "c", "f.yaml")

    def test_a_hugely_negative_int_is_out_of_range_too(self) -> None:
        with pytest.raises(ValueError, match="c is outside 0 to 1"):
            RoundEntry.confidence({"c": -(16**300)}, "c", "f.yaml")


class TestWorkerResultCreatedAt:
    _BASE: ClassVar[dict[str, object]] = {
        "round": 1,
        "author": "a",
        "verdict": "pass",
    }

    def test_a_created_at_that_is_not_rfc3339_is_refused(self) -> None:
        """Ethos validates it on every read (result.go:206)."""
        with pytest.raises(ValueError, match="created_at is not an RFC 3339") as raised:
            WorkerResult.from_mapping({**self._BASE, "created_at": "soon"})
        assert "soon" not in str(raised.value)

    def test_an_rfc3339_created_at_is_accepted(self) -> None:
        WorkerResult.from_mapping({**self._BASE, "created_at": "2026-09-09T05:50:07Z"})

    def test_an_absent_created_at_is_accepted(self) -> None:
        WorkerResult.from_mapping(self._BASE)

    @pytest.mark.parametrize(
        "padded",
        [
            " 2026-09-09T05:50:07Z",
            "2026-09-09T05:50:07Z ",
            "2026-09-09T05:50:07Z\n",
            " ",
        ],
    )
    def test_a_padded_created_at_is_refused(self, padded: str) -> None:
        """Ethos parses the text unmodified (result.go:206)."""
        with pytest.raises(ValueError, match="created_at is not an RFC 3339"):
            WorkerResult.from_mapping({**self._BASE, "created_at": padded})
