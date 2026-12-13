"""One mission directory on disk: the contract and per-round YAML ethos writes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self, final

from quarry.mission_file import MissionFile
from quarry.mission_record import MissionRecord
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
        is dropped, so the decision alone is filed for that round; its round
        is kept even with nothing else in it. A stored review is replaced only
        when the contract holds a decision for that round; with none, the
        stored review stays, and ``--force`` is the way to replace it.
        """
        # Ethos refuses an alias in the contract and in reflections, not in
        # results (round_decisions.go:132; store.go:3748).
        return MissionRecord.assemble(
            self._file("contract.yaml", refuses_aliases=True).mapping(),
            results=self._file("results.yaml").entries("results"),
            reflections=self._file("reflections.yaml", refuses_aliases=True).entries(
                "reflections"
            ),
            default_repo=default_repo,
        )

    def _file(self, name: str, *, refuses_aliases: bool = False) -> MissionFile:
        return MissionFile(
            self._path / name, self._guard, refuses_aliases=refuses_aliases
        )
