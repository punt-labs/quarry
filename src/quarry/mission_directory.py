"""One mission directory on disk: the contract and per-round YAML ethos writes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self, final

from quarry.mission_decisions import RoundDecisions
from quarry.mission_file import MissionFile
from quarry.mission_record import MissionRecord
from quarry.mission_records import MissionContract, MissionRound
from quarry.mission_round_parts import EvaluatorReflection, WorkerResult
from quarry.path_guard import FOLLOW_SYMLINKS

if TYPE_CHECKING:
    from pathlib import Path

    from quarry.path_guard import PathGuard


@final
class MissionDirectory:
    """The sidecar files under ``missions/<id>/``, read one file at a time.

    ``contract.yaml`` is what makes a directory a mission. A directory without
    one — a delegation log left by another checkout, or a partially sealed
    tree — has nothing a sync can file, and :meth:`has_contract` lets the scan
    pass it by. A contract that is present but unreadable is corruption, and
    every reader here raises so the scan records it.

    Every file is read *through* the guard: a store scanning cloned content
    hands in a sealed tree, whose read refuses a symlink at any component
    inside the open itself — a ``contract.yaml`` that is a link, or a mission
    directory that is one, is refused rather than read from wherever it
    points, even if it became a link after the directory was listed.
    """

    __slots__ = ("_guard", "_path")

    _path: Path
    _guard: PathGuard

    def __new__(cls, path: Path, *, guard: PathGuard = FOLLOW_SYMLINKS) -> Self:
        """Bind sidecar reads to a mission path and filesystem guard."""
        self = super().__new__(cls)
        self._path = path
        self._guard = guard
        return self

    @property
    def path(self) -> Path:
        """Expose the mission directory anchoring its guarded sidecar reads."""
        return self._path

    def has_contract(self) -> bool:
        """Return whether ``contract.yaml`` is present — the mark of a mission."""
        return self._file("contract.yaml").present()

    def record(self, default_repo: Path) -> MissionRecord:
        """Parse the mission: its contract and each round, in round order.

        ``contract.yaml`` is read once. Status, ``current_round`` and the
        inline decisions all come from that one parse, so a contract rewritten
        mid-scan cannot pair one version's status with another's decisions.
        *default_repo* stands in for a missing ``repo:``. A round with only a
        contract decision is still a round: its reflection is held in another
        checkout, not missing. A local reflection the decision does not admit
        is dropped, so the decision alone is filed for that round.
        """
        mapping = self._file("contract.yaml").mapping()
        contract = MissionContract.from_mapping(mapping, default_repo=default_repo)
        decisions = RoundDecisions.from_contract(
            mapping, current_round=contract.current_round
        )
        results = {
            r.round: r
            for r in map(
                WorkerResult.from_mapping,
                self._file("results.yaml").entries("results"),
            )
        }
        reflections = {
            r.round: r
            for r in map(
                EvaluatorReflection.from_mapping,
                self._file("reflections.yaml").entries("reflections"),
            )
            if decisions.admits(r)
        }
        numbers = sorted(results.keys() | reflections.keys() | decisions.rounds())
        return MissionRecord(
            contract=contract,
            rounds=tuple(
                MissionRound(n, results.get(n), reflections.get(n), decisions)
                for n in numbers
            ),
        )

    def _file(self, name: str) -> MissionFile:
        return MissionFile(self._path / name, self._guard)
