"""One mission directory on disk: the contract and per-round YAML ethos writes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self, cast, final

import yaml

from quarry.mission_decisions import RoundDecisions
from quarry.mission_records import MissionContract, MissionRound
from quarry.mission_round_parts import EvaluatorReflection, WorkerResult
from quarry.path_guard import FOLLOW_SYMLINKS

if TYPE_CHECKING:
    from collections.abc import Mapping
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
        return self._present("contract.yaml")

    def contract(self, default_repo: Path) -> MissionContract:
        """Parse ``contract.yaml``; *default_repo* stands in for a missing ``repo:``."""
        return MissionContract.from_mapping(
            self._read("contract.yaml"), default_repo=default_repo
        )

    def rounds(self) -> tuple[MissionRound, ...]:
        """Pair each round's result, reflection and decision, in round order.

        A round with only a contract decision is still a round: its reflection
        is held in another checkout, not missing.
        """
        decisions = RoundDecisions.from_contract(self._read("contract.yaml"))
        results = {
            r.round: r
            for r in map(
                WorkerResult.from_mapping, self._entries("results.yaml", "results")
            )
        }
        reflections = {
            r.round: r
            for r in map(
                EvaluatorReflection.from_mapping,
                self._entries("reflections.yaml", "reflections"),
            )
        }
        numbers = sorted(results.keys() | reflections.keys() | decisions.rounds())
        return tuple(
            MissionRound(n, results.get(n), reflections.get(n), decisions)
            for n in numbers
        )

    def _entries(self, name: str, key: str) -> list[Mapping[str, object]]:
        """Return the per-round list under *key*; an absent file is an empty list."""
        if not self._present(name):
            return []
        entries = self._read(name).get(key)
        if entries is None:
            return []
        if not isinstance(entries, list):
            msg = f"{name}: {key!r} is not a list"
            raise ValueError(msg)
        # YAML is a wire boundary: each entry is checked by the record parser.
        return [e for e in entries if isinstance(e, dict)]

    def _present(self, name: str) -> bool:
        """Return whether *name* is here to read: an ``lstat`` of the leaf only.

        Presence is not trust — the guard decides that inside the read. A
        symlink counts as present so that a sealed read refuses it loudly
        (one error line for the mission) rather than the scan passing the
        mission by as "no contract"; the same holds for a real file below a
        mission directory that is itself a link. A directory named like the
        file is not a file and is absent.
        """
        target = self._path / name
        return target.is_symlink() or target.is_file(follow_symlinks=False)

    def _read(self, name: str) -> Mapping[str, object]:
        """Parse *name* as a YAML mapping; an empty file is an empty mapping."""
        data: object = yaml.safe_load(self._guard.read_text(self._path / name))
        if data is None:
            return {}
        if not isinstance(data, dict):
            msg = f"{name} is not a mapping"
            raise ValueError(msg)
        return cast("dict[str, object]", data)
