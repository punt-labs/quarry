"""The two halves of a mission round as ethos writes them to disk."""

from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import repeat
from typing import TYPE_CHECKING, Self, final

from quarry.mission_file import SourceMapping, SourceSequence, TimestampText
from quarry.mission_refusal import MissionRefusalError
from quarry.mission_rules import EthosRules

if TYPE_CHECKING:
    from collections.abc import Mapping

_SOURCE = "reflections.yaml"
_RESULTS = "results.yaml"
# yaml.v3 decode.go:686-692: the YAML 1.1 spellings it accepts for a bool field.
_BOOL_WORDS = {
    **dict.fromkeys(("y", "Y", "yes", "Yes", "YES", "on", "On", "ON"), True),
    **dict.fromkeys(("n", "N", "no", "No", "NO", "off", "Off", "OFF"), False),
}


@final
class RoundEntry:
    """Field readers for one per-round YAML entry, shared by both halves.

    A namespace class rather than free functions (PY-OO-7): the two records
    below parse the same untrusted mapping vocabulary, so the readers have
    one home. Every method is stateless — ``__slots__ = ()``, all static.
    """

    __slots__ = ()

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
    def required(mapping: Mapping[str, object], key: str, source: str) -> str:
        """Return *key* as :meth:`string` does, but blank raises.

        Ethos refuses a blank author (reflection.go:144) and an unlisted
        recommendation (reflection.go:150).
        """
        text = RoundEntry.string(mapping, key, source)
        if not text.strip():
            msg = f"{source}: {key} is blank"
            raise MissionRefusalError(msg)
        return text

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
            raise MissionRefusalError(msg)
        return RoundEntry._written_text(mapping, key) or RoundEntry._canonical(value)

    @staticmethod
    def _written_text(mapping: Mapping[str, object], key: str) -> str:
        """Return *key*'s scalar text as the file wrote it; empty when unrecorded."""
        if isinstance(mapping, SourceMapping):
            return mapping.written(key) or ""
        return ""

    @staticmethod
    def _canonical(value: str | int | float) -> str:
        """Return the text of a scalar built by hand, with no source to read."""
        return str(value).lower() if isinstance(value, bool) else str(value)

    @staticmethod
    def round_number(mapping: Mapping[str, object], source: str) -> int:
        """Return the ``round`` field; ethos numbers rounds from 1, so less raises.

        The message names *source* and the kind of value, never the number.
        """
        value = mapping.get("round")
        if isinstance(value, bool) or not isinstance(value, int):
            msg = (
                f"{source}: round must be an integer (got {RoundEntry.describe(value)})"
            )
            raise MissionRefusalError(msg)
        return RoundEntry._from_one(value, source)

    @staticmethod
    def _from_one(number: int, source: str) -> int:
        """Return *number*, raising when it is below 1."""
        if number < 1:
            msg = f"{source}: round is below 1"
            raise MissionRefusalError(msg)
        return number

    @staticmethod
    def strings(
        mapping: Mapping[str, object], key: str, source: str
    ) -> tuple[str, ...]:
        """Return *key* as a list of strings, each as written; absent reads empty.

        Ethos decodes a list of strings: a null item is ``""``, a scalar item is
        its text, and a scalar in place of the list or a collection in place of
        an item cannot be decoded. The message names the kind, never the value.
        """
        value = mapping.get(key)
        if value is None:
            return ()
        return tuple(
            RoundEntry._item_text(key, source, item, written)
            for item, written in RoundEntry._items(value, key, source)
        )

    @staticmethod
    def _items(value: object, key: str, source: str) -> list[tuple[object, str | None]]:
        """Pair each item of the list *value* with its text as written, if kept."""
        if not isinstance(value, list):
            msg = f"{source}: {key} is not a list (got {RoundEntry.describe(value)})"
            raise MissionRefusalError(msg)
        texts = value.written() if isinstance(value, SourceSequence) else repeat(None)
        return list(zip(value, texts, strict=False))

    @staticmethod
    def _item_text(key: str, source: str, item: object, written: str | None) -> str:
        """Return one list item's text: ``""`` for null, else as written."""
        if item is None:
            return ""
        if not isinstance(item, (str, int, float)):
            kind = RoundEntry.describe(item)
            msg = f"{source}: {key} has an item that is not a string (got {kind})"
            raise MissionRefusalError(msg)
        return RoundEntry._written_or_canonical(item, written)

    @staticmethod
    def _written_or_canonical(item: str | int | float, written: str | None) -> str:
        """Return the text as written, or the canonical text when none was kept."""
        return RoundEntry._canonical(item) if written is None else written

    @staticmethod
    def flag(mapping: Mapping[str, object], key: str, source: str) -> bool:
        """Return *key* as yaml.v3 decodes a bool field; absent or null is false.

        Besides ``true`` and ``false`` it accepts the YAML 1.1 spellings ``y``,
        ``yes`` and ``on`` (true) and ``n``, ``no`` and ``off`` (false), in the
        three letter cases yaml.v3 lists (decode.go:686-692). Anything else, a
        number included, is an error naming the kind.
        """
        value = mapping.get(key)
        if value is None:
            return False
        if isinstance(value, bool):
            return value
        return RoundEntry._bool_word(value, key, source)

    @staticmethod
    def _bool_word(value: object, key: str, source: str) -> bool:
        """Return the bool a YAML 1.1 spelling stands for; anything else raises."""
        word = _BOOL_WORDS.get(value) if isinstance(value, str) else None
        if word is None:
            msg = f"{source}: {key} is not a bool (got {RoundEntry.describe(value)})"
            raise MissionRefusalError(msg)
        return word

    @staticmethod
    def confidence(mapping: Mapping[str, object], key: str, source: str) -> float:
        """Return *key* as a number in [0, 1]; absent or null is 0.0.

        Ethos refuses anything else, NaN included (result.go:200-205). A string
        or a bool is not a number to yaml.v3 either.
        """
        value = mapping.get(key)
        if value is None:
            return 0.0
        number = RoundEntry._real(value, key, source)
        if not 0.0 <= number <= 1.0:
            msg = f"{source}: {key} is outside 0 to 1"
            raise MissionRefusalError(msg)
        return number

    @staticmethod
    def _real(value: object, key: str, source: str) -> float:
        """Return a number as a float; any other kind raises, naming the kind."""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            msg = f"{source}: {key} is not a number (got {RoundEntry.describe(value)})"
            raise MissionRefusalError(msg)
        return RoundEntry._float(value)

    @staticmethod
    def _float(value: float) -> float:
        """Return *value* as a float; an int beyond float range is infinite.

        Infinity is beyond 0 to 1, which the range check then says.
        """
        try:
            return float(value)
        except OverflowError:
            return math.inf if value > 0 else -math.inf

    @staticmethod
    def stamp(mapping: Mapping[str, object], key: str, source: str) -> str:
        """Return *key* as written; absent or null is ``""``, else it is RFC 3339.

        Ethos parses the text unmodified (result.go:206), so padding is refused.
        """
        text = RoundEntry.optional_string(mapping, key, source)
        return EthosRules.created_at(text, source) if text else text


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
        """Parse one result entry; raises ``ValueError`` on a bad ``round``.

        Ethos refuses a ``created_at`` that is not RFC 3339 on every read
        (result.go:206), so it is checked here though no caller keeps it.
        """
        RoundEntry.stamp(mapping, "created_at", _RESULTS)
        return cls(
            round=RoundEntry.round_number(mapping, _RESULTS),
            author=RoundEntry.required(mapping, "author", _RESULTS),
            verdict=EthosRules.verdict(
                RoundEntry.required(mapping, "verdict", _RESULTS), _RESULTS
            ),
            confidence=RoundEntry.confidence(mapping, "confidence", _RESULTS),
            open_questions=RoundEntry.strings(mapping, "open_questions", _RESULTS),
            prose=RoundEntry.optional_string(mapping, "prose", _RESULTS).rstrip(),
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
            round=RoundEntry.round_number(mapping, _SOURCE),
            author=RoundEntry.required(mapping, "author", _SOURCE),
            converging=RoundEntry.flag(mapping, "converging", _SOURCE),
            signals=RoundEntry.strings(mapping, "signals", _SOURCE),
            recommendation=EthosRules.recommendation(
                RoundEntry.required(mapping, "recommendation", _SOURCE), _SOURCE
            ),
            reason=RoundEntry.optional_string(mapping, "reason", _SOURCE).strip(),
            created_at=RoundEntry.stamp(mapping, "created_at", _SOURCE),
        )
