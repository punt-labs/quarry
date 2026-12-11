"""Behaviour of :class:`quarry.mission_filed.FiledRounds` against a real daemon."""

from __future__ import annotations

from typing import TYPE_CHECKING

from quarry.mission_filed import FiledRounds
from quarry.mission_memory import MissionMemoryComposer
from quarry.mission_review import FiledReview
from tests.inproc_daemon import InProcessDaemon
from tests.mission_fixtures import Rounds

if TYPE_CHECKING:
    from pathlib import Path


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
            assert stored.review == FiledReview.of(round_)
            assert not stored.needs_refile(FiledReview.of(round_))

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
