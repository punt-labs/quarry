"""Shared helpers for the Loop 2 (mission memory) tests.

The fixture YAML trios under ``tests/fixtures/missions/`` mirror two real
ethos shapes: a closed mission whose final round has a result and no
reflection, and an older contract with no ``repo:`` key whose current round
is still open. Tests copy them into a throwaway repo-shaped tree so the
ancestor walk never reaches this checkout's own runtime state.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING, final

import yaml

from quarry.mission_records import MissionContract, MissionRound
from quarry.mission_round_parts import EvaluatorReflection, WorkerResult
from tests.inert_git import plant_repository

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

FIXTURE_MISSIONS = Path(__file__).resolve().parent / "fixtures" / "missions"

CLOSED_MISSION = "m-2026-09-09-001"
OPEN_MISSION = "m-2026-09-02-003"


def repo_with_missions(
    root: Path, mission_ids: Iterable[str] = (CLOSED_MISSION, OPEN_MISSION)
) -> Path:
    """Copy the fixture missions into ``root/.punt-labs/ethos/missions/``."""
    plant_repository(root)
    missions_dir = root / ".punt-labs" / "ethos" / "missions"
    missions_dir.mkdir(parents=True, exist_ok=True)
    for mission_id in mission_ids:
        shutil.copytree(FIXTURE_MISSIONS / mission_id, missions_dir / mission_id)
    return root


# The closed fixture's round-1 decision as current ethos records it: it matches
# the round's local reflection (rmh, pivot), so that reflection is admitted.
PIVOT_BY_RMH: dict[str, object] = {
    "id": "0123456789abcdef0123456789abcdef",
    "round": 1,
    "created_at": "2026-09-09T05:50:07Z",
    "author": "rmh",
    "recommendation": "pivot",
}
CONTINUE_BY_DJB: dict[str, object] = {
    **PIVOT_BY_RMH,
    "author": "djb",
    "recommendation": "continue",
}

type Entries = list[dict[str, object]]


class _NoAliasDumper(yaml.SafeDumper):
    """A dumper that never writes an anchor: ethos refuses aliases in records."""

    def ignore_aliases(self, data: object) -> bool:
        """Write every repeated object out in full."""
        return True


def dump_yaml(data: object) -> str:
    """Return *data* as the alias-free YAML ethos writes."""
    return yaml.dump(data, Dumper=_NoAliasDumper)


@final
class MissionTree:
    """Edits to a copied fixture mission that reproduce one checkout's state.

    Two checkouts of one repo share the contract but not the local reflection
    prose, and either can be behind the other. Each edit here turns the copied
    closed fixture into one of those states.
    """

    __slots__ = ()

    @staticmethod
    def directory(repo: Path) -> Path:
        """Return the closed fixture mission's directory inside *repo*."""
        return repo / ".punt-labs" / "ethos" / "missions" / CLOSED_MISSION

    @classmethod
    def decide(cls, repo: Path, entries: Entries, *, keep_prose: bool) -> None:
        """Record the v1 ``round_decisions`` block in the contract.

        Without *keep_prose* the local reflections are gone too: the checkout
        holds only the shared contract, as one that never ran the evaluator.
        """
        contract = cls.directory(repo) / "contract.yaml"
        data = yaml.safe_load(contract.read_text())
        data["round_decisions"] = {"version": 1, "entries": entries}
        contract.write_text(dump_yaml(data))
        if not keep_prose:
            (cls.directory(repo) / "reflections.yaml").unlink()

    @classmethod
    def edit(cls, repo: Path, kind: str, change: Callable[[Entries], Entries]) -> None:
        """Rewrite the ``results`` or ``reflections`` list of the closed fixture."""
        path = cls.directory(repo) / f"{kind}.yaml"
        data = yaml.safe_load(path.read_text())
        data[kind] = change(data[kind])
        path.write_text(dump_yaml(data))


@final
class Rounds:
    """Hand-built records for composer tests that need one exact shape."""

    __slots__ = ()

    @staticmethod
    def contract(**overrides: str | int) -> MissionContract:
        base: dict[str, str | int] = {
            "mission_id": "m-2026-09-02-003",
            "status": "open",
            "created_at": "2026-09-02T12:42:20Z",
            "repo": "/home/someone/quarry",
            "worker": "rmh",
            "evaluator": "djb",
            "current_round": 2,
        }
        base.update(overrides)
        return MissionContract(
            mission_id=str(base["mission_id"]),
            status=str(base["status"]),
            created_at=str(base["created_at"]),
            repo=str(base["repo"]),
            worker=str(base["worker"]),
            evaluator=str(base["evaluator"]),
            current_round=int(base["current_round"]),
        )

    @staticmethod
    def result(number: int = 1, **overrides: object) -> WorkerResult:
        return WorkerResult.from_mapping(
            {
                "round": number,
                "author": "rmh",
                "verdict": "pass",
                "confidence": 0.9,
                "open_questions": ["Two coupling-ratchet metrics were relaxed."],
                "prose": "Round 1: IgnoreRules extracted.\n",
                **overrides,
            }
        )

    @staticmethod
    def reflection(number: int = 1, **overrides: object) -> EvaluatorReflection:
        return EvaluatorReflection.from_mapping(
            {
                "round": number,
                "author": "claude",
                "converging": True,
                "signals": [
                    (
                        "evaluator djb: REJECT — blocker: WatchedTree._watches mutated "
                        "from event-loop and observer threads with no lock; release() "
                        "can abort mid-cleanup and re-leak watches"
                    ),
                    "evaluator djb: major — schedule_tree aborts the whole tree",
                ],
                "recommendation": "continue",
                "reason": "Round 1's DRY consolidation stands.",
                **overrides,
            }
        )

    @classmethod
    def full(cls, number: int = 1) -> MissionRound:
        return MissionRound(number, cls.result(number), cls.reflection(number))
