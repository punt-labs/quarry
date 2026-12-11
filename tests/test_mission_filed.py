"""Behaviour of :class:`quarry.mission_filed.FiledRounds` against a real daemon."""

from __future__ import annotations

from typing import TYPE_CHECKING

from quarry.api import ShowRequest
from quarry.mission_composer import MissionMemoryComposer
from quarry.mission_filed import FiledRounds
from quarry.mission_memory import MissionMemorySync
from quarry.mission_refile import Disposition
from quarry.mission_review import FiledState
from quarry.mission_store import MissionStore
from quarry.mission_sync_types import SyncOptions
from tests.inproc_daemon import InProcessDaemon
from tests.mission_fixtures import (
    CLOSED_MISSION,
    PIVOT_BY_RMH,
    MissionTree,
    Rounds,
    repo_with_missions,
)

if TYPE_CHECKING:
    from pathlib import Path

    from quarry.api import RememberRequest
    from quarry.client import QuarryClient
    from quarry.mission_sync_types import MissionSyncOutcome


class TestIdentityCheckRoundTrip:
    """The stored first page survives the daemon's chunking and scrubbing."""

    def test_header_read_back_from_a_real_daemon_matches(self, tmp_path: Path) -> None:
        contract, round_ = Rounds.contract(), Rounds.full()
        request = MissionMemoryComposer.compose(contract, round_)
        daemon = InProcessDaemon(tmp_path / "daemon")
        with daemon.client() as client:
            outcome = client.await_task(client.remember(request).task_id)
            assert outcome.is_completed, outcome
            filed = FiledRounds(client)
            stored = filed.lookup(request.name, request.collection)
            assert stored is not None
            assert stored.header == MissionMemoryComposer.header(contract, round_)
            assert filed.lookup("mission-quarry-m-0-r9", "memory-rmh") is None
            # The real daemon scopes the listing: the same name is absent elsewhere.
            assert filed.lookup(request.name, "memory-gvr") is None

    def test_an_unchanged_round_reads_back_as_current(self, tmp_path: Path) -> None:
        """Paged and scrubbed by the real daemon, the review line still reads back."""
        contract, round_ = Rounds.contract(), Rounds.full()
        request = MissionMemoryComposer.compose(contract, round_)
        body = f"{request.content}\nContact: someone@example.com at /home/someone/x\n"
        request = request.model_copy(update={"content": body})
        daemon = InProcessDaemon(tmp_path / "daemon")
        with daemon.client() as client:
            assert client.await_task(client.remember(request).task_id).is_completed
            stored = FiledRounds(client).lookup(request.name, request.collection)
            assert stored is not None
            assert stored.state == FiledState.of(round_)
            assert stored.verdict(request.content).disposition is Disposition.KEEP

    def test_a_different_round_under_the_same_name_never_replaces_the_first(
        self, tmp_path: Path
    ) -> None:
        """Two checkouts, one name, different content: first to the writer wins.

        Both syncs see the name absent before either 202 is indexed, so the
        client-side collision check cannot arbitrate. The default write is
        create-if-absent on the daemon's per-collection writer, so the second
        lands as a skip — the first round's chunks are neither replaced nor
        joined by a second set. ``--force`` (``overwrite``) is the one path
        that replaces.
        """
        contract, round_ = Rounds.contract(), Rounds.full()
        first = MissionMemoryComposer.compose(contract, round_)
        other_header = first.content.splitlines()[0].replace("worker rmh", "worker kpz")
        second = first.model_copy(
            update={"content": f"{other_header}\n\nWorker verdict: none\n"}
        )
        daemon = InProcessDaemon(tmp_path / "daemon")
        with daemon.client() as client:
            assert client.await_task(client.remember(first).task_id).is_completed
            outcome = client.await_task(client.remember(second).task_id)
            assert outcome.is_completed, outcome
            assert outcome.results is not None
            assert outcome.results["chunks"] == 0
            assert outcome.results["skipped"] == "exists"
            stored = FiledRounds(client).lookup(first.name, first.collection)
            assert stored is not None
            assert stored.header == MissionMemoryComposer.header(contract, round_)
            forced = second.model_copy(update={"overwrite": True})
            assert client.await_task(client.remember(forced).task_id).is_completed
            restored = FiledRounds(client).lookup(first.name, first.collection)
            assert restored is not None
            assert restored.header == other_header


class TestSyncSettlesAgainstARealDaemon:
    """Whole syncs from several checkouts against the real daemon's storage."""

    @staticmethod
    def _sync(client: QuarryClient, checkout: Path) -> MissionSyncOutcome:
        store = MissionStore.for_repo(checkout)
        assert store is not None
        outcome = MissionMemorySync(client, SyncOptions()).run(
            store.scan(CLOSED_MISSION)
        )
        assert outcome.errors == ()
        return outcome

    @staticmethod
    def _round_one(checkout: Path) -> RememberRequest:
        store = MissionStore.for_repo(checkout)
        assert store is not None
        (_header, request), *_rest = MissionMemorySync.requests(
            store.scan(CLOSED_MISSION)
        )
        return request

    def test_a_previous_release_filing_settles_with_no_ping_pong(
        self, tmp_path: Path
    ) -> None:
        prose = repo_with_missions(tmp_path / "prose")
        MissionTree.decide(prose, [PIVOT_BY_RMH], keep_prose=True)
        thin = repo_with_missions(tmp_path / "thin")
        MissionTree.decide(thin, [PIVOT_BY_RMH], keep_prose=False)
        fullest = self._round_one(prose)
        header = fullest.content.splitlines()[0]
        old = fullest.model_copy(
            update={
                "content": (
                    f"{header}\n\nWorker verdict (self-assessed): pass, "
                    "confidence 0.85\nEvaluator reflection: none — mission "
                    "closed at round 2\n\n## Worker report\nDesign complete.\n"
                )
            }
        )
        daemon = InProcessDaemon(tmp_path / "daemon")
        with daemon.client(settle=True) as client:
            assert client.await_task(client.remember(old).task_id).is_completed
            assert fullest.name in self._sync(client, thin).filed
            assert fullest.name in self._sync(client, prose).filed
            for checkout in (thin, prose, thin, prose):
                assert fullest.name in self._sync(client, checkout).skipped
            page = client.show_page(
                ShowRequest(
                    document=fullest.name, collection=fullest.collection, page=1
                )
            )
            assert "converging: false" in page.text

    def test_a_result_that_arrives_late_is_filed_once(self, tmp_path: Path) -> None:
        checkout = repo_with_missions(tmp_path / "repo")
        results = MissionTree.directory(checkout) / "results.yaml"
        complete = results.read_text()
        MissionTree.edit(checkout, "results", lambda rows: rows[1:])
        name = self._round_one(checkout).name
        daemon = InProcessDaemon(tmp_path / "daemon")
        with daemon.client(settle=True) as client:
            assert name in self._sync(client, checkout).filed
            assert name in self._sync(client, checkout).skipped
            results.write_text(complete)
            assert name in self._sync(client, checkout).filed
            assert name in self._sync(client, checkout).skipped

    def test_a_scrubbed_review_reads_back_as_unchanged(self, tmp_path: Path) -> None:
        """The daemon redacts the address; the stored state still matches."""
        checkout = repo_with_missions(tmp_path / "repo")
        MissionTree.edit(
            checkout,
            "reflections",
            lambda rows: [
                {
                    **rows[0],
                    "author": "rmh someone@example.com",
                    "recommendation": "pivot to /home/someone/plan.md",
                }
            ],
        )
        name = self._round_one(checkout).name
        daemon = InProcessDaemon(tmp_path / "daemon")
        with daemon.client(settle=True) as client:
            assert name in self._sync(client, checkout).filed
            assert name in self._sync(client, checkout).skipped
