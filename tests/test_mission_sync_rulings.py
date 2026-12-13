"""What a filed round keeps when another checkout syncs it, one scenario each."""

from __future__ import annotations

from typing import TYPE_CHECKING

from quarry.api import ShowRequest
from quarry.mission_memory import MissionMemorySync
from quarry.mission_refile import Disposition
from quarry.mission_review import FiledState
from quarry.mission_store import MissionStore
from quarry.mission_stored import StoredRound
from quarry.mission_sync_types import SyncOptions
from tests.inproc_daemon import InProcessDaemon
from tests.mission_fixtures import (
    CLOSED_MISSION,
    PIVOT_BY_RMH,
    MissionTree,
    repo_with_missions,
)

if TYPE_CHECKING:
    from pathlib import Path

    from quarry.api import RememberRequest
    from quarry.client import QuarryClient
    from quarry.mission_sync_types import MissionSyncOutcome

_PROSE = "converging: false"
_FINAL_PROSE = "Evaluator reflection: stop"
_FINAL_REFLECTION: dict[str, object] = {
    "mission": CLOSED_MISSION,
    "round": 2,
    "created_at": "2026-09-09T05:58:00Z",
    "author": "rmh",
    "converging": True,
    "signals": ["evaluator rmh: close it"],
    "recommendation": "stop",
    "reason": "a closing note nobody recorded",
}


def _round(checkout: Path, number: int) -> RememberRequest:
    store = MissionStore.for_repo(checkout)
    assert store is not None
    for _header, request in MissionMemorySync.requests(store.scan(CLOSED_MISSION)):
        if request.name.endswith(f"-r{number}"):
            return request
    raise AssertionError(number)


def _sync(client: QuarryClient, checkout: Path) -> MissionSyncOutcome:
    store = MissionStore.for_repo(checkout)
    assert store is not None
    outcome = MissionMemorySync(client, SyncOptions()).run(store.scan(CLOSED_MISSION))
    assert outcome.errors == ()
    return outcome


def _round_one(checkout: Path) -> RememberRequest:
    store = MissionStore.for_repo(checkout)
    assert store is not None
    (_header, request), *_rest = MissionMemorySync.requests(store.scan(CLOSED_MISSION))
    return request


def _stored(client: QuarryClient, request: RememberRequest) -> str:
    return client.show_page(
        ShowRequest(document=request.name, collection=request.collection, page=1)
    ).text


class TestAFilingKeepsWhatItHolds:
    def test_a_decision_only_sync_leaves_the_stored_evaluator_notes(
        self, tmp_path: Path
    ) -> None:
        """A checkout without reflections.yaml never thins what another filed."""
        prose = repo_with_missions(tmp_path / "prose")
        MissionTree.decide(prose, [PIVOT_BY_RMH], keep_prose=True)
        thin = repo_with_missions(tmp_path / "thin")
        MissionTree.decide(thin, [PIVOT_BY_RMH], keep_prose=False)
        request = _round_one(prose)
        daemon = InProcessDaemon(tmp_path / "daemon")
        with daemon.client(settle=True) as client:
            assert request.name in _sync(client, prose).filed
            assert request.name in _sync(client, thin).skipped
            assert _PROSE in _stored(client, request)

    def test_a_review_without_a_result_never_trades_away_the_worker_report(
        self, tmp_path: Path
    ) -> None:
        """A filing never loses a worker report it already holds."""
        with_result = repo_with_missions(tmp_path / "with-result")
        MissionTree.decide(with_result, [PIVOT_BY_RMH], keep_prose=False)
        without_result = repo_with_missions(tmp_path / "without-result")
        MissionTree.decide(without_result, [PIVOT_BY_RMH], keep_prose=True)
        MissionTree.edit(without_result, "results", lambda rows: rows[1:])
        request = _round_one(with_result)
        daemon = InProcessDaemon(tmp_path / "daemon")
        with daemon.client(settle=True) as client:
            assert request.name in _sync(client, with_result).filed
            assert request.name in _sync(client, without_result).skipped
            assert "Worker verdict (self-assessed)" in _stored(client, request)

    def test_a_round_with_no_recorded_decision_never_erases_a_stored_review(
        self, tmp_path: Path
    ) -> None:
        """A checkout cannot tell a refused reflection from a contract that is behind.

        A contract with no decision for a round may be the authority refusing
        the local reflection, or a checkout whose contract has not pulled that
        decision yet. Nothing in the contract tells the two apart, so the
        stored review stays and ``--force`` is the one way to replace it.
        """
        legacy = repo_with_missions(tmp_path / "legacy")
        authoritative = repo_with_missions(tmp_path / "authoritative")
        MissionTree.decide(authoritative, [PIVOT_BY_RMH], keep_prose=True)
        for checkout in (legacy, authoritative):
            MissionTree.edit(
                checkout, "reflections", lambda rows: [*rows, _FINAL_REFLECTION]
            )
        request = _round(legacy, 2)
        daemon = InProcessDaemon(tmp_path / "daemon")
        with daemon.client(settle=True) as client:
            assert request.name in _sync(client, legacy).filed
            assert _FINAL_PROSE in _stored(client, request)
            assert request.name in _sync(client, authoritative).skipped
            assert _FINAL_PROSE in _stored(client, request)


class TestWhatTheSyncCompares:
    def test_a_late_review_repairs_a_partly_indexed_worker_only_filing(
        self, tmp_path: Path
    ) -> None:
        """A review that arrives after the worker report does not block repair."""
        checkout = repo_with_missions(tmp_path)
        MissionTree.decide(checkout, [PIVOT_BY_RMH], keep_prose=True)
        request = _round_one(checkout)
        worker_only = (
            FiledState.required(request.content)
            .line()
            .replace("review=full", "review=none")
        )
        header = request.content.splitlines()[0]
        stored = StoredRound(f"{header}\n{worker_only}\n", complete=False)
        assert stored.verdict(request.content).disposition is Disposition.WRITE

    def test_a_partly_indexed_filing_is_repaired_from_its_first_page_alone(
        self, tmp_path: Path
    ) -> None:
        """A filing short of pages is written again; no later page is ever read."""
        checkout = repo_with_missions(tmp_path)
        request = _round_one(checkout)
        stored = StoredRound(request.content, complete=False)
        assert stored.verdict(request.content).disposition is Disposition.WRITE

    def test_scrubbed_prose_is_not_a_difference(self, tmp_path: Path) -> None:
        """Only the state line is compared, so the daemon's scrubbing is no change."""
        checkout = repo_with_missions(tmp_path)
        request = _round_one(checkout)
        stored = StoredRound(
            f"{request.content}\nHost: [REDACTED:hostname]\n", complete=True
        )
        composed = f"{request.content}\nHost: build-7.example.com\n"
        assert stored.verdict(composed).disposition is Disposition.KEEP
        assert stored.state == FiledState.required(composed)
