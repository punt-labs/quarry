"""A mission contract and its rounds, read from the ethos sidecar files.

Quarry reads these files; it never calls ethos. The shapes are the ones
``ethos mission`` writes: ``contract.yaml`` (with its inline
``round_decisions``) plus the append-only per-round lists in ``results.yaml``
and ``reflections.yaml``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Self, final

from quarry.mission_decisions import RoundDecision, RoundDecisions
from quarry.mission_file import TimestampText
from quarry.mission_refusal import MissionRefusalError
from quarry.mission_round_parts import RoundEntry

if TYPE_CHECKING:
    from collections.abc import Mapping

    from quarry.mission_round_parts import EvaluatorReflection, WorkerResult

_OPEN = "open"


@final
@dataclass(frozen=True, slots=True)
class MissionContract:
    """The fields of ``contract.yaml`` a memory needs.

    ``repo`` is always present on the record: older contracts have no ``repo:``
    key, so the store supplies the checkout it is scanning as the default.
    """

    mission_id: str
    status: str
    created_at: str
    repo: str
    worker: str
    evaluator: str
    current_round: int

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, object], *, default_repo: Path) -> Self:
        """Parse a contract; raises ``ValueError`` naming the first bad field."""
        return cls(
            mission_id=cls._required(mapping, "mission_id"),
            status=str(mapping.get("status", _OPEN)),
            created_at=cls._created_at(mapping.get("created_at", "")),
            repo=str(mapping.get("repo") or default_repo),
            worker=cls._required(mapping, "worker"),
            evaluator=cls._evaluator(mapping.get("evaluator")),
            current_round=cls._current_round(mapping.get("current_round")),
        )

    @staticmethod
    def _created_at(value: object) -> str:
        """Return the header text; an unquoted timestamp keeps its filed form.

        Earlier releases read it as a datetime, so memories already filed carry
        ``2026-09-09 05:50:07+00:00``; changing it would refile every round.
        """
        if isinstance(value, TimestampText):
            return value.as_datetime_text("created_at")
        if not isinstance(value, str):
            kind = RoundEntry.describe(value)
            msg = f"contract.yaml: created_at is not a string (got {kind})"
            raise MissionRefusalError(msg)
        return value

    @property
    def repo_name(self) -> str:
        """Return the repo's basename — the discriminator in a memory's name."""
        return Path(self.repo).name or "root"

    @property
    def is_open(self) -> bool:
        """Indicate whether the mission contract still permits new work."""
        return self.status == _OPEN

    @staticmethod
    def _required(mapping: Mapping[str, object], key: str) -> str:
        value = mapping.get(key)
        if not isinstance(value, str) or not value.strip():
            msg = f"contract.yaml: {key} is missing or blank"
            raise MissionRefusalError(msg)
        return value

    @staticmethod
    def _evaluator(value: object) -> str:
        """Return the evaluator handle from the pinned mapping or a bare string."""
        if isinstance(value, dict):
            handle = value.get("handle")
            return handle if isinstance(handle, str) else ""
        return value if isinstance(value, str) else ""

    @staticmethod
    def _current_round(value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            msg = (
                "contract.yaml: current_round must be an integer "
                f"(got {RoundEntry.describe(value)})"
            )
            raise MissionRefusalError(msg)
        return RoundDecisions.checked_current_round(value)


@final
@dataclass(frozen=True, slots=True)
class MissionRound:
    """One numbered round: the worker's result and the evaluator's reflection.

    Either half may be absent — a closed mission's final round usually has a
    result and no reflection, and a failed close can freeze a round with
    either half missing. ``None`` is that documented absence. A missing
    reflection is not proof the evaluator never reflected: ethos keeps the
    full reflection local and records only the decision in the contract, which
    ``decisions`` carries. A local reflection the decisions refuse is not
    carried, but ``reflection_rejected`` keeps its round: a memory filed from
    it before the authority existed must be replaced, not left standing.
    :meth:`is_empty` decides file-or-skip.
    """

    number: int
    result: WorkerResult | None  # None: the worker never submitted this round
    # None: no full reflection in this checkout; ``decision`` says whether one exists
    reflection: EvaluatorReflection | None
    decisions: RoundDecisions = field(default_factory=RoundDecisions.legacy)
    # True: a local reflection exists that the contract's decisions refuse
    reflection_rejected: bool = False

    @property
    def decision(self) -> RoundDecision | None:
        """Return this round's recorded decision; ``None`` when none is recorded."""
        return self.decisions.for_round(self.number)

    @property
    def has_result(self) -> bool:
        """Indicate whether this round carries a recorded result."""
        return self.result is not None

    @property
    def has_reflection(self) -> bool:
        """Indicate whether this round carries a recorded reflection."""
        return self.reflection is not None

    @property
    def is_empty(self) -> bool:
        """Return whether the round has nothing to remember: no result, no review."""
        return (
            self.result is None
            and self.reflection is None
            and not self.decision
            and not self.reflection_rejected
        )

    def is_frozen(self, contract: MissionContract) -> bool:
        """Return whether ethos can no longer append to this round.

        ``advance`` requires a reflection, so a round below ``current_round``
        is complete; once the mission is not ``open`` (closed or failed),
        every round is. That immutability is what makes syncing idempotent
        without a ledger.
        """
        return not contract.is_open or self.number < contract.current_round
