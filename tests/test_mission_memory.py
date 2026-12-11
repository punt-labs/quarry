"""Behaviour of the Loop 2 composer and sync, plus the f.3 equivalence guard."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Self, final
from unittest.mock import patch

import pytest
import yaml
from typer.testing import CliRunner

from quarry.__main__ import app
from quarry.api import RememberRequest
from quarry.client import (
    QuarryClient,
    QuarryConnectionError,
    QuarryError,
    TargetResolver,
)
from quarry.client.transport import Response
from quarry.ingestion.section_splitter import SectionSplitter
from quarry.mcp_missions import MissionTools
from quarry.mission_memory import MissionMemoryComposer, MissionMemorySync
from quarry.mission_record import MissionRecord
from quarry.mission_records import MissionRound
from quarry.mission_store import MissionScan, MissionStore
from quarry.mission_sync_types import SyncOptions
from tests.mission_fixtures import CLOSED_MISSION, Rounds, repo_with_missions

if TYPE_CHECKING:
    from collections.abc import Mapping

runner = CliRunner()

_EXPECTED_HEADER = (
    "# Mission m-2026-09-02-003 — round 1 (repo quarry, worker rmh, "
    "evaluator djb, created 2026-09-02T12:42:20Z)"
)


@final
class FakeDaemon:
    """A transport that answers ``/v1/documents`` and ``/v1/show`` from a table.

    ``pages`` maps ``(collection, document name)`` to its stored body — the
    daemon scopes a listing and a show to the collection it is given, so a
    same-named document elsewhere is not listed and is a 404, and so is an
    unknown name. ``dropped`` maps a key to the page numbers whose chunks are
    missing, the shape of a partial filing: the listing reports fewer indexed
    pages than total pages and a show of a dropped page is a 404. Every
    listing's and show's query params are kept in ``listed`` and ``shown``.
    ``show_status`` overrides every listing and show response (for the
    non-404 failure path). ``remember_errors`` maps a document name to the
    error its remember raises (a 503, a dropped connection). Non-2xx statuses
    raise the same typed :class:`HttpError` the real transport classifies, so
    the client sees exactly what a live daemon would send it.
    """

    __slots__ = (
        "dropped",
        "listed",
        "pages",
        "remember_errors",
        "remembered",
        "show_status",
        "shown",
    )

    pages: dict[tuple[str, str], str]
    dropped: dict[tuple[str, str], set[int]]
    remembered: list[dict[str, object]]
    listed: list[dict[str, str]]
    shown: list[dict[str, str]]
    show_status: int
    remember_errors: dict[str, QuarryError]

    def __new__(
        cls,
        pages: dict[tuple[str, str], str] | None = None,
        *,
        show_status: int = 0,
        remember_errors: dict[str, QuarryError] | None = None,
        dropped: dict[tuple[str, str], set[int]] | None = None,
    ) -> Self:
        self = super().__new__(cls)
        self.pages = dict(pages or {})
        self.dropped = dict(dropped or {})
        self.remembered = []
        self.listed = []
        self.shown = []
        self.show_status = show_status
        self.remember_errors = dict(remember_errors or {})
        return self

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json_body: Mapping[str, object] | None = None,
        timeout: float | None = None,
    ) -> Response:
        base = path.split("?")[0]
        if base == "/v1/documents":
            return self._list(dict(params or {}))
        if base == "/v1/show":
            return self._show(dict(params or {}))
        if base == "/v1/remember":
            body = dict(json_body or {})
            if (error := self.remember_errors.get(str(body.get("name")))) is not None:
                raise error
            self.remembered.append(body)
            return Response(202, {"task_id": "t", "status": "accepted"})
        raise AssertionError(f"unexpected {method} {base}")

    def client(self) -> QuarryClient:
        return QuarryClient(self)

    def _list(self, query: dict[str, str]) -> Response:
        if self.show_status:
            raise QuarryError.from_response(self.show_status, {"error": "boom"})
        self.listed.append(query)
        collection = query.get("collection", "")
        rows = [self._info(key) for key in self.pages if key[0] == collection]
        return Response(200, {"total_documents": len(rows), "documents": rows})

    def _show(self, query: dict[str, str]) -> Response:
        if self.show_status:
            raise QuarryError.from_response(self.show_status, {"error": "boom"})
        self.shown.append(query)
        key = (query.get("collection", ""), query.get("document", ""))
        if key not in self.pages:
            raise QuarryError.from_response(404, {"error": "not found"})
        if "page" not in query:
            return Response(200, self._info(key))
        number = int(query["page"])
        if number in self.dropped.get(key, set()):
            raise QuarryError.from_response(404, {"error": "page not found"})
        return Response(
            200,
            {
                "document_name": key[1],
                "page_number": number,
                "text": self._split(key)[number - 1],
            },
        )

    def _split(self, key: tuple[str, str]) -> list[str]:
        """Return the stored pages: the daemon keeps one heading section each."""
        return SectionSplitter.markdown().split(self.pages[key]) or [""]

    def _info(self, key: tuple[str, str]) -> dict[str, object]:
        """Return the catalog row a listing or a metadata show answers with."""
        total = len(self._split(key))
        indexed = total - len(self.dropped.get(key, set()))
        return {
            "document_name": key[1],
            "document_path": "",
            "collection": key[0],
            "total_pages": total,
            "chunk_count": indexed,
            "indexed_pages": indexed,
            "ingestion_timestamp": "",
        }


@final
class DownDaemon:
    """A transport whose every request is a refused connection."""

    __slots__ = ()

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json_body: Mapping[str, object] | None = None,
        timeout: float | None = None,
    ) -> Response:
        raise QuarryConnectionError(
            "Cannot connect to remote quarry server at http://127.0.0.1:8420",
            "http://127.0.0.1:8420",
        )


class TestComposer:
    def test_document_name_carries_repo_id_and_round(self) -> None:
        name = MissionMemoryComposer.document_name(Rounds.contract(), Rounds.full())
        assert name == "mission-quarry-m-2026-09-02-003-r1"

    def test_collection_is_the_workers_memory(self) -> None:
        """The write and the existence check both name ``memory-<worker>``."""
        contract = Rounds.contract(worker="gvr")
        assert MissionMemoryComposer.collection(contract) == "memory-gvr"
        assert MissionMemoryComposer.compose(contract, Rounds.full()).collection == (
            "memory-gvr"
        )

    def test_header_is_the_identity_key(self) -> None:
        assert MissionMemoryComposer.header(Rounds.contract(), Rounds.full()) == (
            _EXPECTED_HEADER
        )

    def test_compose_golden(self) -> None:
        req = MissionMemoryComposer.compose(Rounds.contract(), Rounds.full())
        assert req.name == "mission-quarry-m-2026-09-02-003-r1"
        assert req.agent_handle == "rmh"
        assert req.collection == "memory-rmh"  # named, not left to server routing
        assert req.memory_type == "observation"
        assert req.overwrite is False  # create-if-absent: the daemon arbitrates
        assert req.format_hint == "markdown"
        first_signal = Rounds.reflection().signals[0]
        assert len(first_signal) > 100  # the fixture exercises the cut
        assert req.summary == (
            f"m-2026-09-02-003 r1 (quarry): worker pass/continue — {first_signal[:100]}"
        )

    def test_document_sections_in_order(self) -> None:
        doc = MissionMemoryComposer.document(Rounds.contract(), Rounds.full())
        lines = doc.splitlines()
        assert lines[0] == _EXPECTED_HEADER
        assert lines[2] == "Worker verdict (self-assessed): pass, confidence 0.90"
        assert lines[3] == (
            "Evaluator reflection: continue (converging: true), authored by claude"
        )
        order = [
            "## Reflection signals",
            "## Recommendation",
            "## Open questions (worker)",
            "## Worker report",
        ]
        positions = [doc.index(section) for section in order]
        assert positions == sorted(positions)
        assert "- evaluator djb: major — schedule_tree aborts the whole tree" in doc
        assert "continue — Round 1's DRY consolidation stands." in doc
        assert doc.rstrip().endswith("Round 1: IgnoreRules extracted.")

    def test_reflectionless_final_round_of_a_closed_mission(self) -> None:
        contract = Rounds.contract(status="closed", current_round=2)
        round_ = MissionRound(2, Rounds.result(2), None)
        doc = MissionMemoryComposer.document(contract, round_)
        assert "Evaluator reflection: none — mission closed at round 2" in doc
        assert "## Reflection signals" not in doc
        assert "## Recommendation" not in doc
        assert MissionMemoryComposer.summary(contract, round_) == (
            "m-2026-09-02-003 r2 (quarry): worker pass/closed"
        )

    def test_resultless_round(self) -> None:
        round_ = MissionRound(1, None, Rounds.reflection(1))
        doc = MissionMemoryComposer.document(Rounds.contract(), round_)
        assert "Worker verdict: none — no result submitted" in doc
        assert "## Worker report" not in doc
        assert MissionMemoryComposer.summary(Rounds.contract(), round_).startswith(
            "m-2026-09-02-003 r1 (quarry): worker none/continue — "
        )

    def test_no_open_questions_omits_the_section(self) -> None:
        round_ = MissionRound(
            1, Rounds.result(1, open_questions=[]), Rounds.reflection(1)
        )
        assert "## Open questions" not in MissionMemoryComposer.document(
            Rounds.contract(), round_
        )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return repo_with_missions(tmp_path / "quarry")


def _scan(repo: Path, mission_id: str = "") -> MissionScan:
    store = MissionStore.for_repo(repo)
    assert store is not None
    return store.scan(mission_id)


def _closed_round_names(repo: Path) -> tuple[str, str]:
    """Return the document names of the closed fixture mission's two rounds."""
    first, second = (
        req.name for _h, req in MissionMemorySync.requests(_scan(repo, CLOSED_MISSION))
    )
    return first, second


class TestRequests:
    def test_frozen_non_empty_rounds_only_in_order(self, repo: Path) -> None:
        store = MissionStore.for_repo(repo)
        assert store is not None
        names = [req.name for _h, req in MissionMemorySync.requests(store.scan())]
        assert names == [
            "mission-quarry-m-2026-09-02-003-r1",
            "mission-quarry-m-2026-09-09-001-r1",
            "mission-quarry-m-2026-09-09-001-r2",
        ]

    def test_empty_round_is_skipped_with_an_info_line(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        record = MissionRecord(
            Rounds.contract(status="closed"), (MissionRound(1, None, None),)
        )
        with caplog.at_level("INFO", logger="quarry.mission_memory"):
            assert MissionMemorySync.requests(MissionScan((record,), ())) == []
        assert any(
            "neither result nor reflection" in r.getMessage() for r in caplog.records
        )


_DECISION_ID = "0123456789abcdef0123456789abcdef"


def _adopt_inline_decisions(repo: Path, entries: list[dict[str, object]]) -> None:
    """Rewrite the closed fixture the way current ethos stores it.

    The contract carries the bounded v1 ``round_decisions`` block and the full
    reflection prose stays local to the checkout that wrote it, so the shared
    tree has no ``reflections.yaml``.
    """
    mission = repo / ".punt-labs" / "ethos" / "missions" / CLOSED_MISSION
    (mission / "reflections.yaml").unlink()
    contract = mission / "contract.yaml"
    data = yaml.safe_load(contract.read_text())
    data["round_decisions"] = {"version": 1, "entries": entries}
    contract.write_text(yaml.safe_dump(data))


class TestInlineRoundDecisions:
    """A round whose full reflection is local-only is not a round never reflected."""

    def test_recorded_recommendation_stands_in_for_the_absent_reflection(
        self, repo: Path
    ) -> None:
        _adopt_inline_decisions(
            repo,
            [
                {
                    "id": _DECISION_ID,
                    "round": 1,
                    "created_at": "2026-09-09T05:50:07Z",
                    "author": "rmh",
                    "recommendation": "pivot",
                }
            ],
        )
        (_h1, first), _second = MissionMemorySync.requests(_scan(repo, CLOSED_MISSION))
        assert first.summary == "m-2026-09-09-001 r1 (quarry): worker pass/pivot"
        assert (
            "Evaluator reflection: pivot, authored by rmh — submitted; the full "
            "reflection is not available in this checkout"
        ) in first.content
        assert "Evaluator reflection: none" not in first.content

    def test_round_without_a_decision_under_v1_was_never_reflected(
        self, repo: Path
    ) -> None:
        _adopt_inline_decisions(
            repo,
            [
                {
                    "id": _DECISION_ID,
                    "round": 1,
                    "created_at": "2026-09-09T05:50:07Z",
                    "author": "rmh",
                    "recommendation": "pivot",
                }
            ],
        )
        _first, (_h2, second) = MissionMemorySync.requests(_scan(repo, CLOSED_MISSION))
        assert second.summary == "m-2026-09-09-001 r2 (quarry): worker pass/closed"
        assert (
            "Evaluator reflection: never submitted — mission closed at round 2"
        ) in second.content

    @staticmethod
    def decide_with_local_reflection(repo: Path, decision: dict[str, object]) -> None:
        """Add the v1 block to the closed fixture, keeping its local reflection."""
        contract = repo / ".punt-labs/ethos/missions" / CLOSED_MISSION / "contract.yaml"
        data = yaml.safe_load(contract.read_text())
        data["round_decisions"] = {"version": 1, "entries": [decision]}
        contract.write_text(yaml.safe_dump(data))

    def test_a_decision_overrides_a_conflicting_local_reflection(
        self, repo: Path
    ) -> None:
        """The fixture's local reflection says pivot by rmh; ethos decided continue."""
        self.decide_with_local_reflection(
            repo,
            {
                "id": _DECISION_ID,
                "round": 1,
                "created_at": "2026-09-09T05:50:07Z",
                "author": "djb",
                "recommendation": "continue",
            },
        )
        (_h1, first), _second = MissionMemorySync.requests(_scan(repo, CLOSED_MISSION))
        assert first.summary == "m-2026-09-09-001 r1 (quarry): worker pass/continue"
        assert "Evaluator reflection: continue, authored by djb" in first.content
        assert "## Reflection signals" not in first.content
        assert "pivot" not in first.content

    def test_a_local_reflection_matching_the_decision_is_rendered(
        self, repo: Path
    ) -> None:
        self.decide_with_local_reflection(
            repo,
            {
                "id": _DECISION_ID,
                "round": 1,
                "created_at": "2026-09-09T05:50:07Z",
                "author": "rmh",
                "recommendation": "pivot",
            },
        )
        (_h1, first), _second = MissionMemorySync.requests(_scan(repo, CLOSED_MISSION))
        assert "## Reflection signals" in first.content
        assert first.summary.startswith(
            "m-2026-09-09-001 r1 (quarry): worker pass/pivot — CRITICAL"
        )


class TestRun:
    @staticmethod
    def _sync(
        daemon: FakeDaemon, *, force: bool = False, dry_run: bool = False
    ) -> MissionMemorySync:
        return MissionMemorySync(
            daemon.client(), SyncOptions(force=force, dry_run=dry_run)
        )

    def test_files_every_unfiled_round(self, repo: Path) -> None:
        daemon = FakeDaemon()
        outcome = self._sync(daemon).run(_scan(repo))
        assert len(outcome.filed) == 3
        assert outcome.skipped == ()
        assert outcome.errors == ()
        assert [r["name"] for r in daemon.remembered] == list(outcome.filed)
        assert {r["agent_handle"] for r in daemon.remembered} == {"rmh", "gvr"}

    def test_already_filed_round_is_skipped(self, repo: Path) -> None:
        store = MissionStore.for_repo(repo)
        assert store is not None
        _header, req = MissionMemorySync.requests(store.scan(CLOSED_MISSION))[0]
        daemon = FakeDaemon({(req.collection, req.name): req.content})
        outcome = self._sync(daemon).run(store.scan(CLOSED_MISSION))
        assert outcome.skipped == (req.name,)
        assert req.name not in [r["name"] for r in daemon.remembered]

    def test_a_stale_filed_round_is_refiled_over_itself(self, repo: Path) -> None:
        """Same round, older body (filed before the decision or reflection)."""
        store = MissionStore.for_repo(repo)
        assert store is not None
        header, req = MissionMemorySync.requests(store.scan(CLOSED_MISSION))[0]
        stale = f"{header}\n\nWorker verdict: none — no result submitted\n"
        daemon = FakeDaemon({(req.collection, req.name): stale})
        outcome = self._sync(daemon).run(store.scan(CLOSED_MISSION))
        assert req.name in outcome.filed
        assert outcome.skipped == ()
        refiled = next(r for r in daemon.remembered if r["name"] == req.name)
        assert refiled["overwrite"] is True
        assert refiled["content"] == req.content

    def test_existence_check_is_scoped_to_the_workers_collection(
        self, repo: Path
    ) -> None:
        """The listing and the page read name ``memory-<worker>``, nothing wider."""
        store = MissionStore.for_repo(repo)
        assert store is not None
        _header, req = MissionMemorySync.requests(store.scan(CLOSED_MISSION))[0]
        daemon = FakeDaemon({(req.collection, req.name): req.content})
        self._sync(daemon).run(store.scan(CLOSED_MISSION))
        assert daemon.listed == [{"collection": f"memory-{req.agent_handle}"}]
        assert daemon.shown[0]["document"] == req.name
        assert daemon.shown[0]["collection"] == f"memory-{req.agent_handle}"

    def test_same_name_in_another_collection_is_filed_not_skipped(
        self, repo: Path
    ) -> None:
        """A document held only elsewhere is not this worker's memory of the round."""
        store = MissionStore.for_repo(repo)
        assert store is not None
        header, req = MissionMemorySync.requests(store.scan(CLOSED_MISSION))[0]
        daemon = FakeDaemon({("default", req.name): header})
        outcome = self._sync(daemon).run(store.scan(CLOSED_MISSION))
        assert req.name in outcome.filed
        assert outcome.skipped == ()
        assert next(r["name"] for r in daemon.remembered) == req.name

    def test_default_path_posts_create_if_absent(self, repo: Path) -> None:
        """The normal write never carries overwrite: a racing same-name write
        with different content is refused on the daemon's serialized writer,
        not clobbered."""
        daemon = FakeDaemon()
        self._sync(daemon).run(_scan(repo))
        assert daemon.remembered
        assert all(r["overwrite"] is False for r in daemon.remembered)

    def test_force_refiles_a_matching_key(self, repo: Path) -> None:
        """``--force`` is the only path that posts ``overwrite``."""
        store = MissionStore.for_repo(repo)
        assert store is not None
        header, req = MissionMemorySync.requests(store.scan(CLOSED_MISSION))[0]
        daemon = FakeDaemon({(req.collection, req.name): header})
        outcome = self._sync(daemon, force=True).run(store.scan(CLOSED_MISSION))
        assert req.name in outcome.filed
        assert daemon.remembered[0]["overwrite"] is True
        assert daemon.remembered[0]["content"] == req.content

    def test_force_on_an_unfiled_round_still_creates_if_absent(
        self, repo: Path
    ) -> None:
        """``--force`` re-files a matching key; a first filing needs no overwrite."""
        daemon = FakeDaemon()
        self._sync(daemon, force=True).run(_scan(repo, CLOSED_MISSION))
        assert daemon.remembered
        assert all(r["overwrite"] is False for r in daemon.remembered)

    def test_mission_name_collision_is_error_not_overwrite(self, repo: Path) -> None:
        """A name another checkout's round holds is never replaced, even by --force."""
        store = MissionStore.for_repo(repo)
        assert store is not None
        _header, req = MissionMemorySync.requests(store.scan(CLOSED_MISSION))[0]
        other = (
            "# Mission m-2026-09-09-001 — round 1 (repo quarry, worker kpz, created …)"
        )
        daemon = FakeDaemon({(req.collection, req.name): other})
        outcome = self._sync(daemon, force=True).run(store.scan(CLOSED_MISSION))
        assert req.name not in outcome.filed
        assert any(e.startswith(f"name collision: {req.name}") for e in outcome.errors)
        assert req.name not in [r["name"] for r in daemon.remembered]

    def test_dry_run_posts_nothing(self, repo: Path) -> None:
        daemon = FakeDaemon()
        outcome = self._sync(daemon, dry_run=True).run(_scan(repo))
        assert len(outcome.filed) == 3
        assert outcome.dry_run is True
        assert daemon.remembered == []

    def test_non_404_show_failure_is_an_error_not_a_skip(self, repo: Path) -> None:
        daemon = FakeDaemon(show_status=500)
        outcome = self._sync(daemon).run(_scan(repo, CLOSED_MISSION))
        assert outcome.filed == ()
        assert outcome.skipped == ()
        assert all("HTTP 500" in e for e in outcome.errors)
        assert len(outcome.errors) == 2
        assert daemon.remembered == []

    def test_connection_error_on_remember_is_recorded_and_the_run_continues(
        self, repo: Path
    ) -> None:
        """Design f.1: a QuarryConnectionError on remember → recorded, run continues."""
        first, second = _closed_round_names(repo)
        dropped = QuarryConnectionError(
            "Cannot connect to remote quarry server at http://127.0.0.1:8420",
            "http://127.0.0.1:8420",
        )
        daemon = FakeDaemon(remember_errors={first: dropped})
        outcome = self._sync(daemon).run(_scan(repo, CLOSED_MISSION))
        assert outcome.filed == (second,)
        assert outcome.errors == (f"{first}: {dropped.message}",)
        assert [r["name"] for r in daemon.remembered] == [second]

    def test_http_failure_on_a_later_remember_keeps_the_earlier_tally(
        self, repo: Path
    ) -> None:
        """A 503 on the Nth round must not discard the rounds filed before it."""
        first, second = _closed_round_names(repo)
        queue_full = QuarryError.from_response(503, {"error": "queue full"})
        daemon = FakeDaemon(remember_errors={second: queue_full})
        outcome = self._sync(daemon).run(_scan(repo, CLOSED_MISSION))
        assert outcome.filed == (first,)
        assert outcome.errors == (f"{second}: daemon returned HTTP 503: queue full",)
        assert [r["name"] for r in daemon.remembered] == [first]

    def test_daemon_down_on_the_existence_check_is_one_error_per_round(
        self, repo: Path
    ) -> None:
        sync = MissionMemorySync(QuarryClient(DownDaemon()), SyncOptions())
        outcome = sync.run(_scan(repo, CLOSED_MISSION))
        assert outcome.filed == ()
        assert outcome.skipped == ()
        assert len(outcome.errors) == 2
        assert all("Cannot connect" in e for e in outcome.errors)

    def test_scan_errors_are_carried_into_the_outcome(self, repo: Path) -> None:
        bad = repo / ".punt-labs" / "ethos" / "missions" / "m-2026-09-30-001"
        bad.mkdir()
        (bad / "contract.yaml").write_text("mission_id: [oops\n")
        outcome = self._sync(FakeDaemon()).run(_scan(repo))
        assert len(outcome.filed) == 3
        assert any("m-2026-09-30-001" in e for e in outcome.errors)

    def test_for_repo_without_a_tree_is_empty(self, tmp_path: Path) -> None:
        bare = tmp_path / "bare"
        bare.mkdir()
        (bare / ".git").mkdir()
        outcome = MissionMemorySync.for_repo(bare, FakeDaemon().client(), SyncOptions())
        assert outcome.filed == ()
        assert outcome.errors == ()

    def test_for_repo_without_a_tree_but_a_mission_id_is_an_error(
        self, tmp_path: Path
    ) -> None:
        """Asking for one mission where there is no tree at all is not 'filed 0'."""
        bare = tmp_path / "bare"
        bare.mkdir()
        (bare / ".git").mkdir()
        outcome = MissionMemorySync.for_repo(
            bare, FakeDaemon().client(), SyncOptions(mission_id="m-9999-99-99-999")
        )
        assert outcome.filed == ()
        assert outcome.errors == (
            (
                f"mission m-9999-99-99-999 not found: "
                f"no .punt-labs/ethos/missions/ above {bare}"
            ),
        )


_PIVOT_BY_RMH: dict[str, object] = {
    "id": _DECISION_ID,
    "round": 1,
    "created_at": "2026-09-09T05:50:07Z",
    "author": "rmh",
    "recommendation": "pivot",
}


def _first_closed_request(repo: Path) -> RememberRequest:
    """Return what the closed fixture's round 1 composes in *repo* right now."""
    (_header, request), _second = MissionMemorySync.requests(
        _scan(repo, CLOSED_MISSION)
    )
    return request


class TestUpgradeOnlyRefile:
    """A filed round is rewritten only toward what the authority now admits."""

    @staticmethod
    def _sync(daemon: FakeDaemon, *, force: bool = False) -> MissionMemorySync:
        return MissionMemorySync(daemon.client(), SyncOptions(force=force))

    def test_a_late_decision_only_sync_keeps_a_full_filing(self, repo: Path) -> None:
        """The checkout without the prose must not overwrite the one with it."""
        full = _first_closed_request(repo)
        _adopt_inline_decisions(repo, [_PIVOT_BY_RMH])
        decided = _first_closed_request(repo)
        assert "## Reflection signals" not in decided.content
        daemon = FakeDaemon({(full.collection, full.name): full.content})
        outcome = self._sync(daemon).run(_scan(repo, CLOSED_MISSION))
        assert full.name in outcome.skipped
        assert full.name not in [r["name"] for r in daemon.remembered]

    def test_a_decision_only_filing_is_upgraded_by_the_reflection(
        self, repo: Path
    ) -> None:
        full = _first_closed_request(repo)
        other = repo.parent / "other"
        _adopt_inline_decisions(repo_with_missions(other), [_PIVOT_BY_RMH])
        decided = _first_closed_request(other)
        daemon = FakeDaemon({(full.collection, full.name): decided.content})
        outcome = self._sync(daemon).run(_scan(repo, CLOSED_MISSION))
        assert full.name in outcome.filed
        refiled = next(r for r in daemon.remembered if r["name"] == full.name)
        assert refiled["overwrite"] is True
        assert refiled["content"] == full.content

    def test_an_unchanged_decision_only_filing_is_skipped(self, repo: Path) -> None:
        _adopt_inline_decisions(repo, [_PIVOT_BY_RMH])
        decided = _first_closed_request(repo)
        daemon = FakeDaemon({(decided.collection, decided.name): decided.content})
        outcome = self._sync(daemon).run(_scan(repo, CLOSED_MISSION))
        assert decided.name in outcome.skipped

    def test_a_filing_the_authority_overrules_is_refiled(self, repo: Path) -> None:
        """Stored prose from a reflection the decision now rejects is replaced."""
        full = _first_closed_request(repo)
        overruling: dict[str, object] = {
            **_PIVOT_BY_RMH,
            "author": "djb",
            "recommendation": "continue",
        }
        TestInlineRoundDecisions.decide_with_local_reflection(repo, overruling)
        decided = _first_closed_request(repo)
        daemon = FakeDaemon({(full.collection, full.name): full.content})
        outcome = self._sync(daemon).run(_scan(repo, CLOSED_MISSION))
        assert full.name in outcome.filed
        refiled = next(r for r in daemon.remembered if r["name"] == full.name)
        assert refiled["content"] == decided.content
        assert "pivot" not in str(refiled["content"])

    def test_a_partial_filing_is_refiled_not_an_error(self, repo: Path) -> None:
        """A page the daemon lost means the filing is incomplete, not unreadable."""
        full = _first_closed_request(repo)
        key = (full.collection, full.name)
        daemon = FakeDaemon({key: full.content}, dropped={key: {2}})
        outcome = self._sync(daemon).run(_scan(repo, CLOSED_MISSION))
        assert outcome.errors == ()
        assert full.name in outcome.filed
        refiled = next(r for r in daemon.remembered if r["name"] == full.name)
        assert refiled["overwrite"] is True

    def test_force_repairs_a_partial_filing(self, repo: Path) -> None:
        full = _first_closed_request(repo)
        key = (full.collection, full.name)
        daemon = FakeDaemon({key: full.content}, dropped={key: {2}})
        outcome = self._sync(daemon, force=True).run(_scan(repo, CLOSED_MISSION))
        assert outcome.errors == ()
        assert full.name in outcome.filed

    def test_one_listing_per_collection_and_no_catalog_rescan(self, repo: Path) -> None:
        """Filed names come from one listing per collection, not a show per round."""
        requests = [req for _h, req in MissionMemorySync.requests(_scan(repo))]
        daemon = FakeDaemon({(r.collection, r.name): r.content for r in requests})
        outcome = self._sync(daemon).run(_scan(repo))
        assert len(outcome.skipped) == len(requests)
        collections = sorted(q["collection"] for q in daemon.listed)
        assert collections == sorted({r.collection for r in requests})
        assert all("page" in q for q in daemon.shown)


class TestRejectedReflectionRounds:
    def test_a_round_with_only_a_rejected_reflection_is_still_filed(
        self, repo: Path
    ) -> None:
        """The reflection is refused, so the round files as never reflected."""
        mission = repo / ".punt-labs/ethos/missions" / CLOSED_MISSION
        results = yaml.safe_load((mission / "results.yaml").read_text())
        results["results"] = results["results"][:1]
        (mission / "results.yaml").write_text(yaml.safe_dump(results))
        reflections = yaml.safe_load((mission / "reflections.yaml").read_text())
        late = {**reflections["reflections"][0], "round": 2}
        reflections["reflections"].append(late)
        (mission / "reflections.yaml").write_text(yaml.safe_dump(reflections))
        TestInlineRoundDecisions.decide_with_local_reflection(repo, _PIVOT_BY_RMH)
        composed = MissionMemorySync.requests(_scan(repo, CLOSED_MISSION))
        names = [req.name for _h, req in composed]
        assert names == [
            "mission-quarry-m-2026-09-09-001-r1",
            "mission-quarry-m-2026-09-09-001-r2",
        ]
        second = composed[1][1].content
        assert "Evaluator reflection: never submitted" in second


class TestFourSurfaceParity:
    def test_cli_and_mcp_produce_identical_requests(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The CLI verb and the MCP tool post the same ordered RememberRequests."""
        monkeypatch.chdir(repo)
        via_cli = FakeDaemon()
        with patch.object(TargetResolver, "connect", return_value=via_cli.client()):
            result = runner.invoke(app, ["--json", "missions", "sync"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["filed"]

        via_mcp = FakeDaemon()
        text = MissionTools(connect=via_mcp.client).missions_sync()
        assert text.startswith("▶  Mission memories: filed 3")

        cli_requests = [RememberRequest.model_validate(b) for b in via_cli.remembered]
        mcp_requests = [RememberRequest.model_validate(b) for b in via_mcp.remembered]
        assert cli_requests == mcp_requests
        assert len(cli_requests) == 3
