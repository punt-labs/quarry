"""A parsed mission: its contract and every numbered round, read together."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Self, final

from quarry.mission_decisions import RoundDecisions
from quarry.mission_records import MissionContract, MissionRound
from quarry.mission_round_parts import EvaluatorReflection, WorkerResult

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path


@final
@dataclass(frozen=True, slots=True)
class MissionRecord:
    """A parsed mission directory: its contract and every numbered round."""

    contract: MissionContract
    rounds: tuple[MissionRound, ...]

    @classmethod
    def assemble(
        cls,
        mapping: Mapping[str, object],
        *,
        results: list[Mapping[str, object]],
        reflections: list[Mapping[str, object]],
        default_repo: Path,
    ) -> Self:
        """Build the record from one parse of the contract and the round files.

        Status, ``current_round`` and the inline decisions all come from the
        one *mapping*, so a contract rewritten mid-scan cannot pair one
        version's status with another's decisions. *default_repo* stands in for
        a missing ``repo:``. A round with only a contract decision is still a
        round: its reflection is held in another checkout, not missing. A
        local reflection the decision does not admit is dropped, so the
        decision alone is filed for that round; its round is kept even with
        nothing else in it, so the memory filed from the refused reflection is
        replaced by what the authority says.
        """
        contract = MissionContract.from_mapping(mapping, default_repo=default_repo)
        decisions = RoundDecisions.from_contract(
            mapping, current_round=contract.current_round
        )
        admitted, rejected = cls._split(reflections, decisions, contract.current_round)
        return cls(
            contract=contract,
            rounds=cls._rounds(results, admitted, rejected, decisions),
        )

    def frozen_rounds(self) -> tuple[MissionRound, ...]:
        """Return the rounds ethos can no longer append to."""
        return tuple(r for r in self.rounds if r.is_frozen(self.contract))

    @staticmethod
    def _rounds(
        results: list[Mapping[str, object]],
        admitted: dict[int, EvaluatorReflection],
        rejected: set[int],
        decisions: RoundDecisions,
    ) -> tuple[MissionRound, ...]:
        """Return every numbered round any of the sources mentions, in order.

        A round is flagged as having a refused reflection only when no other
        reflection for it was admitted.
        """
        by_round = {r.round: r for r in map(WorkerResult.from_mapping, results)}
        numbers = by_round.keys() | admitted.keys() | decisions.rounds() | rejected
        refused = rejected - admitted.keys()
        return tuple(
            MissionRound(
                n,
                by_round.get(n),
                admitted.get(n),
                decisions,
                reflection_rejected=n in refused,
            )
            for n in sorted(numbers)
        )

    @classmethod
    def _split(
        cls,
        entries: list[Mapping[str, object]],
        decisions: RoundDecisions,
        current_round: int,
    ) -> tuple[dict[int, EvaluatorReflection], set[int]]:
        """Split the local reflections into admitted ones and refused rounds.

        A refused round is kept only when the mission reached it: a refused
        reflection numbered past ``current_round`` names no round that ran,
        so it must not conjure a memory.
        """
        local = [EvaluatorReflection.from_mapping(entry) for entry in entries]
        refused = cls._refused(local, decisions)
        return cls._admitted(local, decisions), cls._reached(refused, current_round)

    @staticmethod
    def _admitted(
        local: list[EvaluatorReflection], decisions: RoundDecisions
    ) -> dict[int, EvaluatorReflection]:
        """Return the reflections the contract's decisions admit, by round."""
        return {r.round: r for r in local if decisions.admits(r)}

    @staticmethod
    def _refused(
        local: list[EvaluatorReflection], decisions: RoundDecisions
    ) -> set[int]:
        """Return the rounds with a local reflection the decisions do not admit."""
        return {r.round for r in local if not decisions.admits(r)}

    @staticmethod
    def _reached(rounds: set[int], current_round: int) -> set[int]:
        """Return the rounds the mission got to: 1 through ``current_round``."""
        return {n for n in rounds if 1 <= n <= current_round}
