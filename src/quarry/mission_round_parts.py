"""The two halves of a mission round as ethos writes them to disk."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Self, final

from quarry.mission_file import SourceMapping, TimestampText

if TYPE_CHECKING:
    from collections.abc import Mapping

_SOURCE = "reflections.yaml"


@final
class RoundEntry:
    """Field readers for one per-round YAML entry, shared by both halves.

    A namespace class rather than free functions (PY-OO-7): the two records
    below parse the same untrusted mapping vocabulary, so the readers have
    one home. Every method is stateless — ``__slots__ = ()``, all static.
    """

    __slots__ = ()

    @staticmethod
    def text(mapping: Mapping[str, object], key: str) -> str:
        """Return *key* as text; a missing value reads as ``""``."""
        value = mapping.get(key)
        if isinstance(value, str):
            return value
        return "" if value is None else str(value)

    @staticmethod
    def describe(value: object) -> str:
        """Name *value*'s kind for an error line, never the value itself.

        The value may be private reflection prose; the kind is enough to find it.
        """
        if value is None:
            return "null"
        if isinstance(value, TimestampText):
            return "unquoted timestamp"
        return type(value).__name__

    @staticmethod
    def string(mapping: Mapping[str, object], key: str, source: str) -> str:
        """Return a required *key* the way yaml.v3 decodes it into a string field.

        An absent key reads as ``""``. An explicit null is not absent: yaml.v3
        decodes it to ``""`` and ethos then refuses the empty value, so it raises.
        """
        if key not in mapping:
            return ""
        return RoundEntry._scalar_text(mapping, key, source)

    @staticmethod
    def optional_string(mapping: Mapping[str, object], key: str, source: str) -> str:
        """Return *key* as :meth:`string` does, but a null is allowed and reads ``""``.

        Ethos accepts an empty ``created_at``.
        """
        if mapping.get(key) is None:
            return ""
        return RoundEntry._scalar_text(mapping, key, source)

    @staticmethod
    def _scalar_text(mapping: Mapping[str, object], key: str, source: str) -> str:
        """Return a scalar as yaml.v3 gives a string field: its text as written.

        A collection cannot be decoded into a string. The message names the
        kind of value, never the value: it may be private reflection prose.
        """
        value = mapping[key]
        if not isinstance(value, (str, int, float)):
            msg = f"{source}: {key} is not a string (got {RoundEntry.describe(value)})"
            raise ValueError(msg)
        text = RoundEntry._canonical(value)
        if isinstance(mapping, SourceMapping):
            return mapping.written(key, text)
        return text

    @staticmethod
    def _canonical(value: str | int | float) -> str:
        """Return the text of a scalar built by hand, with no source to read."""
        return str(value).lower() if isinstance(value, bool) else str(value)

    @staticmethod
    def round_number(mapping: Mapping[str, object]) -> int:
        """Return the ``round`` field; ethos numbers rounds from 1, so less raises."""
        value = mapping.get("round")
        if isinstance(value, bool) or not isinstance(value, int):
            msg = f"round must be an integer, got {value!r}"
            raise ValueError(msg)
        return RoundEntry._from_one(value)

    @staticmethod
    def _from_one(number: int) -> int:
        """Return *number*, raising when it is below 1."""
        if number < 1:
            msg = f"round {number} is below 1"
            raise ValueError(msg)
        return number

    @staticmethod
    def strings(mapping: Mapping[str, object], key: str) -> tuple[str, ...]:
        """Return *key* as a tuple of strings; anything else reads as empty."""
        value = mapping.get(key)
        if not isinstance(value, list):
            return ()
        return tuple(str(item) for item in value)

    @staticmethod
    def number(mapping: Mapping[str, object], key: str) -> float:
        """Return *key* as a float; a missing or non-numeric value reads as 0.0."""
        value = mapping.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0.0
        return float(value)


@final
@dataclass(frozen=True, slots=True)
class WorkerResult:
    """One ``results.yaml`` entry: the worker's own submission for a round.

    ``verdict`` is the worker's self-assessment, not the evaluator's judgement;
    the composer labels it that way.
    """

    round: int
    author: str
    verdict: str
    confidence: float
    open_questions: tuple[str, ...]
    prose: str

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, object]) -> Self:
        """Parse one result entry; raises ``ValueError`` on a bad ``round``."""
        return cls(
            round=RoundEntry.round_number(mapping),
            author=RoundEntry.text(mapping, "author"),
            verdict=RoundEntry.text(mapping, "verdict"),
            confidence=RoundEntry.number(mapping, "confidence"),
            open_questions=RoundEntry.strings(mapping, "open_questions"),
            prose=RoundEntry.text(mapping, "prose").rstrip(),
        )


@final
@dataclass(frozen=True, slots=True)
class EvaluatorReflection:
    """One ``reflections.yaml`` entry: the round's distilled review signals."""

    round: int
    author: str
    converging: bool
    signals: tuple[str, ...]
    recommendation: str
    reason: str
    created_at: str = ""

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, object]) -> Self:
        """Parse one reflection entry; raises ``ValueError`` on a bad ``round``."""
        return cls(
            round=RoundEntry.round_number(mapping),
            author=RoundEntry.string(mapping, "author", _SOURCE),
            converging=mapping.get("converging") is True,
            signals=RoundEntry.strings(mapping, "signals"),
            recommendation=RoundEntry.string(mapping, "recommendation", _SOURCE),
            reason=RoundEntry.text(mapping, "reason").strip(),
            created_at=RoundEntry.optional_string(
                mapping, "created_at", _SOURCE
            ).strip(),
        )
