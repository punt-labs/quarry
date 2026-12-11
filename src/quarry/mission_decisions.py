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
from typing import TYPE_CHECKING, Self, final

from quarry.mission_round_parts import RoundEntry

if TYPE_CHECKING:
    from collections.abc import Mapping, Set

_KEY = "round_decisions"
_VERSION = 1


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


@final
class RoundDecisions:
    """Every round's recorded decision, or the absence of the authority itself.

    ``recorded`` is whether the contract carries the block at all. It is what
    makes a missing decision meaningful: under the block, a round without an
    entry was never decided.
    """

    __slots__ = ("_by_round", "_recorded")

    _by_round: Mapping[int, RoundDecision]
    _recorded: bool

    def __new__(cls, decisions: tuple[RoundDecision, ...], *, recorded: bool) -> Self:
        """Index *decisions* by round; a round decided twice is corruption."""
        self = super().__new__(cls)
        by_round: dict[int, RoundDecision] = {}
        for decision in decisions:
            if decision.round in by_round:
                msg = f"contract.yaml: {_KEY} round {decision.round} is decided twice"
                raise ValueError(msg)
            by_round[decision.round] = decision
        self._by_round = by_round
        self._recorded = recorded
        return self

    @classmethod
    def legacy(cls) -> Self:
        """Return the authority of a contract that predates ``round_decisions``."""
        return cls((), recorded=False)

    @classmethod
    def from_contract(cls, contract: Mapping[str, object]) -> Self:
        """Parse the block from a contract mapping; raises on an unreadable one.

        An unreadable block is not treated as absent: that would turn every
        decided round into "never decided" and file it under the wrong claim.
        """
        if _KEY not in contract:
            return cls.legacy()
        block = contract[_KEY]
        if not isinstance(block, dict):
            msg = f"contract.yaml: {_KEY} is not a mapping"
            raise ValueError(msg)
        version = block.get("version")
        if isinstance(version, bool) or version != _VERSION:
            msg = f"contract.yaml: {_KEY} version must be {_VERSION}, got {version!r}"
            raise ValueError(msg)
        entries = block.get("entries")
        if not isinstance(entries, list):
            msg = f"contract.yaml: {_KEY} 'entries' is not a list"
            raise ValueError(msg)
        return cls(
            tuple(cls._entry(index, entry) for index, entry in enumerate(entries)),
            recorded=True,
        )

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

    @staticmethod
    def _entry(index: int, entry: object) -> RoundDecision:
        if not isinstance(entry, dict):
            msg = f"contract.yaml: {_KEY} entry {index} is not a mapping"
            raise ValueError(msg)
        recommendation = RoundEntry.text(entry, "recommendation").strip()
        if not recommendation:
            msg = f"contract.yaml: {_KEY} entry {index} has no recommendation"
            raise ValueError(msg)
        return RoundDecision(
            round=RoundEntry.round_number(entry),
            author=RoundEntry.text(entry, "author"),
            recommendation=recommendation,
        )
