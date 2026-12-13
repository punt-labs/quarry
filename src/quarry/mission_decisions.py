"""The inline ``round_decisions`` authority ethos keeps in ``contract.yaml``.

Ethos writes each round's evaluator decision into the shared contract as a
bounded, versioned block and keeps the full reflection prose local to the
checkout that wrote it. So a round with no ``reflections.yaml`` entry is one of
two different things: decided, with the detail held elsewhere; or never
decided at all. Only a contract that carries the block can tell them apart —
under it, a round with no entry has no decision; without it (an older
contract), absence says nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Self, cast, final

from quarry.mission_file import IntText, SourceMapping, TimestampText
from quarry.mission_refusal import MissionRefusalError
from quarry.mission_round_parts import RoundEntry
from quarry.mission_rules import EthosRules

if TYPE_CHECKING:
    from collections.abc import Mapping, Set

    from quarry.mission_round_parts import EvaluatorReflection

_KEY = "round_decisions"
_VERSION = 1
_BLOCK_KEYS = frozenset({"version", "entries"})
_ENTRY_KEYS = frozenset({"id", "round", "created_at", "author", "recommendation"})


@final
@dataclass(frozen=True, slots=True)
class RoundDecision:
    """One decision entry: who decided a round and what they recommended.

    These are the only fields quarry reads; they are the public part of a
    reflection, so filing them never publishes the local prose.
    """

    round: int
    author: str
    recommendation: str
    decision_id: str = ""  # ethos's id; two decisions alike but for it differ
    created_at: str = ""  # the instant ethos pairs a reflection to this decision by


@final
class RoundDecisions:
    """Every round's recorded decision, or the absence of the authority itself.

    ``recorded`` is whether the contract carries the block at all. It is what
    makes a missing decision meaningful: under the block, a round without an
    entry was never decided.
    """

    __slots__ = ("_by_round", "_recorded")

    MAX_ROUNDS: Final = 10_000
    """The most rounds a contract may claim.

    Ethos missions run a handful of rounds. A bound far above any real
    mission keeps a corrupt or hostile ``current_round`` from sizing work.
    """

    _by_round: Mapping[int, RoundDecision]
    _recorded: bool

    def __new__(cls, decisions: tuple[RoundDecision, ...], *, recorded: bool) -> Self:
        """Index *decisions* by round; a round decided twice is corruption."""
        self = super().__new__(cls)
        by_round: dict[int, RoundDecision] = {}
        for decision in decisions:
            if decision.round in by_round:
                msg = f"contract.yaml: {_KEY} has a round decided twice"
                raise MissionRefusalError(msg)
            by_round[decision.round] = decision
        self._by_round = by_round
        self._recorded = recorded
        return self

    @classmethod
    def legacy(cls) -> Self:
        """Return the authority of a contract that predates ``round_decisions``."""
        return cls((), recorded=False)

    @classmethod
    def from_contract(
        cls, contract: Mapping[str, object], *, current_round: int
    ) -> Self:
        """Parse the block from a contract mapping; raises on an unreadable one.

        An unreadable block is not treated as absent: that would turn every
        decided round into "never decided" and file it under the wrong claim.
        Ethos advances past a round only by deciding it, so a block that does
        not decide every round below *current_round*, or decides one beyond
        it, is a broken history rather than a round never reflected on.
        """
        if _KEY not in contract:
            return cls.legacy()
        entries = cls._entries(contract[_KEY])
        decisions = cls(
            tuple(cls._entry(index, entry) for index, entry in enumerate(entries)),
            recorded=True,
        )
        decisions._check_history(current_round)
        return decisions

    @property
    def recorded(self) -> bool:
        """Indicate whether the contract carries the decision authority."""
        return self._recorded

    def rounds(self) -> Set[int]:
        """Return the round numbers that have a recorded decision."""
        return self._by_round.keys()

    def for_round(self, number: int) -> RoundDecision | None:
        """Return round *number*'s decision; ``None`` when none is recorded."""
        return self._by_round.get(number)

    def admits(self, reflection: EvaluatorReflection) -> bool:
        """Return whether a local reflection may stand for its round.

        Under the block the decision is the authority: a local reflection that
        does not match its round's decision on author, recommendation and
        creation time (ethos pairs them by all three, and by a non-empty time),
        or has no decision at all, was never accepted and is ignored. A contract
        without the block has no authority to check against.
        """
        if not self._recorded:
            return True
        decision = self._by_round.get(reflection.round)
        return (
            decision is not None
            and decision.author == reflection.author.strip()
            and decision.recommendation == reflection.recommendation.strip()
            and bool(reflection.created_at)
            and decision.created_at == reflection.created_at
        )

    @classmethod
    def checked_current_round(cls, current_round: int) -> int:
        """Return *current_round*, raising unless it lies in 1 .. ``MAX_ROUNDS``.

        The contract comes from whatever checkout is being synced, so this is
        the boundary where a hostile or corrupt value is stopped before any
        code sizes work by it.
        """
        if current_round < 1:
            msg = "contract.yaml: current_round is below 1"
            raise MissionRefusalError(msg)
        if current_round > cls.MAX_ROUNDS:
            msg = (
                "contract.yaml: current_round is above the "
                f"limit of {cls.MAX_ROUNDS} rounds"
            )
            raise MissionRefusalError(msg)
        return current_round

    def _check_history(self, current_round: int) -> None:
        """Raise unless the decisions are exactly rounds 1 .. *current_round*.

        Ethos numbers rounds from 1, so a round or a ``current_round`` below 1
        is not a history at all; read as one, a round 0 would be filed as a
        memory of a round that never ran. The cost is linear in the entries,
        never in ``current_round``: once every round is known to lie in
        1 .. *current_round* and none repeats, the crossed rounds are complete
        exactly when ``current_round - 1`` of them are decided.
        """
        self.checked_current_round(current_round)
        for number in self._by_round:
            self._check_round(number, current_round)
        crossed = sorted(n for n in self._by_round if n < current_round)
        if len(crossed) != current_round - 1:
            msg = f"contract.yaml: {_KEY} has no decision for a crossed round"
            raise MissionRefusalError(msg)

    @staticmethod
    def _check_round(number: int, current_round: int) -> None:
        """Raise unless decided round *number* lies in 1 .. *current_round*."""
        if number < 1:
            msg = f"contract.yaml: {_KEY} has a round below 1"
            raise MissionRefusalError(msg)
        if number > current_round:
            msg = f"contract.yaml: {_KEY} has a round past current_round"
            raise MissionRefusalError(msg)

    @staticmethod
    def _entries(block: object) -> list[object]:
        """Return the block's entry list after checking its shape and version."""
        if not isinstance(block, dict):
            msg = f"contract.yaml: {_KEY} is not a mapping"
            raise MissionRefusalError(msg)
        fields = cast("dict[str, object]", block)
        RoundDecisions._require_literal_keys(block)
        RoundDecisions._require_version(block)
        entries = fields.get("entries")
        if not isinstance(entries, list):
            msg = f"contract.yaml: {_KEY} 'entries' is not a list"
            raise MissionRefusalError(msg)
        return cast("list[object]", entries)

    @staticmethod
    def _require_version(block: Mapping[str, object]) -> None:
        """Raise unless the block's ``version`` is the int node written as ``1``.

        YAML 1.0 and true compare equal to 1 in Python; ethos requires an int
        node whose text is exactly 1 (round_decisions.go:116), so 0x1 is out.
        The type is checked first: an int of thousands of digits has no ``str``.
        """
        version = block.get("version")
        is_int = isinstance(version, int) and not isinstance(version, bool)
        if not is_int or RoundDecisions._written_version(block) != str(_VERSION):
            msg = (
                f"contract.yaml: {_KEY} version must be {_VERSION} "
                f"(got {RoundEntry.describe(version)})"
            )
            raise MissionRefusalError(msg)

    @staticmethod
    def _written_version(block: Mapping[str, object]) -> str:
        """Return the version's text as written, or the int's own text."""
        if isinstance(block, SourceMapping) and (text := block.written("version")):
            return text
        return str(block.get("version"))

    @staticmethod
    def _require_literal_keys(block: Mapping[str, object]) -> None:
        """Raise unless a merge into the block adds nothing ethos would not read.

        Ethos reads the block's literal ``version`` and ``entries`` nodes
        (round_decisions.go:101); a merge may only repeat those two keys, as a
        mapping. A field that exists only through ``<<`` is no node of the
        block, and an operand with any other key is an unknown field.
        """
        if isinstance(block, SourceMapping) and "<<" in block.keys_as_written():
            RoundDecisions._require_block_merge(block)

    @staticmethod
    def _require_block_merge(block: SourceMapping) -> None:
        """Raise unless the literal keys are present and each operand is the block's."""
        literal = {key for key in block.keys_as_written() if key != "<<"}
        operands = block.merge_operands()
        is_known = all(map(RoundDecisions._is_block_operand, operands))
        if not (literal >= _BLOCK_KEYS and is_known):
            msg = f"contract.yaml: {_KEY} takes more than its keys from a merge"
            raise MissionRefusalError(msg)

    @staticmethod
    def _is_block_operand(operand: tuple[str | None, ...] | None) -> bool:
        """Return whether a merge operand is a mapping of only the block's keys."""
        return operand is not None and all(key in _BLOCK_KEYS for key in operand)

    @staticmethod
    def _entry(index: int, entry: object) -> RoundDecision:
        if not isinstance(entry, dict):
            msg = f"contract.yaml: {_KEY} entry {index} is not a mapping"
            raise MissionRefusalError(msg)
        fields = cast("dict[str, object]", entry)
        RoundDecisions._refuse_extra_keys(index, fields)
        where = f"contract.yaml: {_KEY} entry {index}"
        return RoundDecision(
            round=RoundEntry.round_number(fields, where),
            author=RoundDecisions._text(index, fields, "author"),
            recommendation=EthosRules.recommendation(
                RoundDecisions._text(index, fields, "recommendation", strip=False),
                where,
            ),
            decision_id=RoundDecisions._keyed_text(index, fields, "id"),
            created_at=EthosRules.created_at(
                RoundDecisions._text(index, fields, "created_at", strip=False), where
            ),
        )

    @staticmethod
    def _refuse_extra_keys(index: int, entry: Mapping[str, object]) -> None:
        """Raise when the entry node writes any key beyond the five ethos writes.

        Ethos reads the entry's own nodes (round_decisions.go:107), so a ``<<``
        merge key is a sixth key whatever it merges in. The message never names
        the key: it may be private text.
        """
        written = (
            entry.keys_as_written()
            if isinstance(entry, SourceMapping)
            else tuple(entry)
        )
        if any(key not in _ENTRY_KEYS for key in written):
            msg = f"contract.yaml: {_KEY} entry {index} has an unexpected key"
            raise MissionRefusalError(msg)

    @staticmethod
    def _text(
        index: int, entry: Mapping[str, object], field: str, *, strip: bool = True
    ) -> str:
        """Return a required string field, stripped unless *strip* is false.

        A field ethos validates as written (round_decisions.go:60-63) is read
        with *strip* false, so padding is refused as ethos refuses it.

        Ethos writes both fields as non-blank strings. Coercing a number or a
        missing value to text would file an attribution ethos never made.
        """
        text = RoundDecisions._optional_text(index, entry, field, strip=strip)
        if not text:
            msg = f"contract.yaml: {_KEY} entry {index} has no {field}"
            raise MissionRefusalError(msg)
        return text

    @staticmethod
    def _keyed_text(index: int, entry: Mapping[str, object], field: str) -> str:
        """Return a string field that must be present; its value may be blank.

        Ethos writes exactly five keys per entry (round_decisions.go:67), so a
        missing one means the entry is not ethos's.
        """
        if field not in entry:
            msg = f"contract.yaml: {_KEY} entry {index} has no {field}"
            raise MissionRefusalError(msg)
        return RoundDecisions._optional_text(index, entry, field)

    @staticmethod
    def _optional_text(
        index: int, entry: Mapping[str, object], field: str, *, strip: bool = True
    ) -> str:
        """Return a string field, stripped, or ``""`` when absent; else corruption.

        An explicit null is not an absent key: ethos rejects it.
        """
        if field not in entry:
            return ""
        value = entry[field]
        # Ethos accepts only a string node: not null, not a number, and not an
        # unquoted timestamp, which yaml.v3 tags as a timestamp.
        if not isinstance(value, str) or isinstance(value, TimestampText | IntText):
            msg = (
                f"contract.yaml: {_KEY} entry {index} {field} is not a string "
                f"(got {RoundEntry.describe(value)})"
            )
            raise MissionRefusalError(msg)
        return value.strip() if strip else value
