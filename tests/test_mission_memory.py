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
from quarry.mission_admission import QueueAdmission
from quarry.mission_composer import MissionMemoryComposer
from quarry.mission_memory import MissionMemorySync
from quarry.mission_record import MissionRecord
from quarry.mission_records import MissionRound
from quarry.mission_review import FiledState
from quarry.mission_store import MissionScan, MissionStore
from quarry.mission_sync_types import MissionSyncOutcome, SyncOptions
from quarry.run_halt import RunHalt
from quarry.scrub import Scrubber, ScrubConfig
from tests.inert_git import plant_repository
from tests.mission_fixtures import (
    CLOSED_MISSION,
    CONTINUE_BY_DJB,
    PIVOT_BY_RMH,
    MissionTree,
    Rounds,
    dump_yaml,
    repo_with_missions,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

runner = CliRunner()

_EXPECTED_HEADER = (
    "# Mission m-2026-09-02-003 — round 1 (repo quarry, worker rmh, "
    "evaluator djb, created 2026-09-02T12:42:20Z)"
)


_QUEUE_FULL_BODY = {
    "error": "ingest queue full; request not accepted, retry shortly",
    "status": "rejected",
}


@final
class _SlowClock:
    """A clock that only a sleep advances, so a retry loop runs instantly."""

    __slots__ = ("delays", "now")

    delays: list[float]
    now: float

    def __new__(cls) -> Self:
        self = super().__new__(cls)
        self.delays = []
        self.now = 0.0
        return self

    def sleep(self, seconds: float) -> None:
        self.delays.append(seconds)
        self.now += seconds

    def admission(self) -> QueueAdmission:
        return QueueAdmission(clock=lambda: self.now, sleep=self.sleep)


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
        "refusals",
        "remember_errors",
        "remembered",
        "scrub",
        "show_status",
        "shown",
    )

    pages: dict[tuple[str, str], str]
    dropped: dict[tuple[str, str], set[int]]
    remembered: list[dict[str, object]]
    listed: list[dict[str, str]]
    shown: list[dict[str, str]]
    show_status: int
    refusals: int
    scrub: Callable[[str], str] | None
    remember_errors: dict[str, QuarryError]

    def __new__(
        cls,
        pages: dict[tuple[str, str], str] | None = None,
        *,
        show_status: int = 0,
        remember_errors: dict[str, QuarryError] | None = None,
        dropped: dict[tuple[str, str], set[int]] | None = None,
        refusals: int = 0,
        scrub: Callable[[str], str] | None = None,
    ) -> Self:
        self = super().__new__(cls)
        self.refusals = refusals
        self.scrub = scrub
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
            if self.refusals:
                self.refusals -= 1
                raise QuarryError.from_response(503, _QUEUE_FULL_BODY)
            if (error := self.remember_errors.get(str(body.get("name")))) is not None:
                raise error
            self.remembered.append(body)
            if self.scrub is not None:
                key = (str(body["collection"]), str(body["name"]))
                self.pages[key] = self.scrub(str(body["content"]))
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
        assert lines[1].startswith(
            "Filed state: v1 result=yes review=full source=reflection digest="
        )
        assert lines[2] == ""
        assert lines[3] == "Worker verdict (self-assessed): pass, confidence 0.90"
        assert lines[4] == (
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
    contract.write_text(dump_yaml(data))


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
        contract.write_text(dump_yaml(data))

    def test_an_older_reflection_is_not_filed_as_a_newer_decisions_review(
        self, repo: Path
    ) -> None:
        """Same round, author and recommendation, but ethos pairs by timestamp."""
        self.decide_with_local_reflection(
            repo, {**_PIVOT_BY_RMH, "created_at": "2026-09-10T00:00:00Z"}
        )
        (_h1, first), _second = MissionMemorySync.requests(_scan(repo, CLOSED_MISSION))
        assert "## Reflection signals" not in first.content
        assert FiledState.required(first.content).review == "decision"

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

    def test_an_unquoted_timestamp_matches_the_quoted_decision_timestamp(
        self, repo: Path
    ) -> None:
        """Ethos keeps the timestamp text as written; a datetime must not differ."""
        self.decide_with_local_reflection(repo, _PIVOT_BY_RMH)
        reflections = repo / ".punt-labs/ethos/missions" / CLOSED_MISSION
        path = reflections / "reflections.yaml"
        text = path.read_text()
        quoted = 'created_at: "2026-09-09T05:50:07Z"'
        assert quoted in text
        path.write_text(text.replace(quoted, "created_at: 2026-09-09T05:50:07Z"))
        (_h1, first), _second = MissionMemorySync.requests(_scan(repo, CLOSED_MISSION))
        assert "## Reflection signals" in first.content

    @staticmethod
    def write_contract_value(repo: Path, key: str, value: str) -> None:
        """Write *value* (YAML source text) as the contract's top-level *key*."""
        path = repo / ".punt-labs/ethos/missions" / CLOSED_MISSION / "contract.yaml"
        data = yaml.safe_load(path.read_text())
        data[key] = "PLACEHOLDER"
        path.write_text(dump_yaml(data).replace("PLACEHOLDER", value))

    def test_an_unquoted_decision_timestamp_is_refused_as_ethos_refuses_it(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Ethos requires each decision value to be a string node (!!str)."""
        self.decide_with_local_reflection(repo, _PIVOT_BY_RMH)
        mission = repo / ".punt-labs/ethos/missions" / CLOSED_MISSION
        path = mission / "contract.yaml"
        text = path.read_text()
        quoted = next(
            q for q in ("'2026-09-09T05:50:07Z'", '"2026-09-09T05:50:07Z"') if q in text
        )
        path.write_text(text.replace(quoted, "2026-09-09T05:50:07Z"))
        scan = _scan(repo, CLOSED_MISSION)
        assert scan.missions == ()
        (error,) = scan.errors
        assert CLOSED_MISSION in error
        assert "created_at is not a string (got unquoted timestamp)" in caplog.text
        assert "2026-09-09T05:50:07Z" not in caplog.text

    @staticmethod
    def corrupt_reflection(repo: Path, field: str, value: str) -> None:
        """Write *value* (YAML source text) as round 1's *field* in reflections.yaml."""
        path = repo / ".punt-labs/ethos/missions" / CLOSED_MISSION / "reflections.yaml"
        data = yaml.safe_load(path.read_text())
        data["reflections"][0][field] = "PLACEHOLDER"
        path.write_text(dump_yaml(data).replace("PLACEHOLDER", value))

    @pytest.mark.parametrize("contract", ["v1", "legacy"])
    @pytest.mark.parametrize("field", ["author", "recommendation", "created_at"])
    @pytest.mark.parametrize("value", ["[secret-prose]", "{secret: prose}"])
    def test_a_non_scalar_reflection_field_is_a_sync_error_without_its_value(
        self,
        repo: Path,
        caplog: pytest.LogCaptureFixture,
        contract: str,
        field: str,
        value: str,
    ) -> None:
        """Yaml.v3 cannot decode a collection into a string; neither do we.

        The error line carries only the exception class by design; the detail
        goes to the log and names the file, field and type — never the value.
        """
        if contract == "v1":
            self.decide_with_local_reflection(repo, _PIVOT_BY_RMH)
        self.corrupt_reflection(repo, field, value)
        scan = _scan(repo, CLOSED_MISSION)
        assert scan.missions == ()
        (error,) = scan.errors
        assert CLOSED_MISSION in error
        assert f"reflections.yaml: {field} is not a string (got " in caplog.text
        assert "secret" not in caplog.text

    @pytest.mark.parametrize("contract", ["v1", "legacy"])
    @pytest.mark.parametrize("field", ["author", "recommendation"])
    def test_a_null_reflection_author_or_recommendation_is_a_sync_error(
        self,
        repo: Path,
        caplog: pytest.LogCaptureFixture,
        contract: str,
        field: str,
    ) -> None:
        """Yaml.v3 decodes null to "", which ethos then refuses as empty."""
        if contract == "v1":
            self.decide_with_local_reflection(repo, _PIVOT_BY_RMH)
        self.corrupt_reflection(repo, field, "null")
        scan = _scan(repo, CLOSED_MISSION)
        assert scan.missions == ()
        (error,) = scan.errors
        assert CLOSED_MISSION in error
        assert f"reflections.yaml: {field} is not a string (got null)" in caplog.text

    def test_a_null_reflection_created_at_reads_as_absent(self, repo: Path) -> None:
        """Ethos allows an empty ``created_at``; it just cannot pair a decision."""
        self.decide_with_local_reflection(repo, _PIVOT_BY_RMH)
        self.corrupt_reflection(repo, "created_at", "null")
        scan = _scan(repo, CLOSED_MISSION)
        assert scan.errors == ()
        (_h1, first), _second = MissionMemorySync.requests(scan)
        assert "## Reflection signals" not in first.content

    @pytest.mark.parametrize("word", ["no", "yes", "on", "off", "n", "y"])
    def test_a_yaml_1_1_boolean_word_is_a_string_as_yaml_v3_reads_it(
        self, repo: Path, word: str
    ) -> None:
        """Only true and false are booleans in YAML 1.2, which ethos reads."""
        self.decide_with_local_reflection(repo, {**_PIVOT_BY_RMH, "author": word})
        self.corrupt_reflection(repo, "author", word)
        scan = _scan(repo, CLOSED_MISSION)
        assert scan.errors == ()
        (_h1, first), _second = MissionMemorySync.requests(scan)
        assert f"authored by {word}" in first.content
        assert "## Reflection signals" in first.content

    @pytest.mark.parametrize(
        ("written", "decided", "pairs"),
        [
            ("0x10", "0x10", True),
            ("0x10", "16", False),
            ("007", "007", True),
            ("007", "7", False),
            ("1.5e+3", "1.5e+3", True),
            ("1e3", "1000.0", False),
            ("True", "True", True),
            ("True", "true", False),
        ],
    )
    def test_a_reflection_scalar_pairs_by_the_text_as_written(
        self, repo: Path, written: str, decided: str, *, pairs: bool
    ) -> None:
        """Yaml.v3 decodes any scalar into a string field as its source text."""
        self.decide_with_local_reflection(repo, {**_PIVOT_BY_RMH, "author": decided})
        self.corrupt_reflection(repo, "author", written)
        scan = _scan(repo, CLOSED_MISSION)
        assert scan.errors == ()
        (_h1, first), _second = MissionMemorySync.requests(scan)
        assert ("## Reflection signals" in first.content) is pairs

    def test_an_unquoted_number_in_a_decision_stays_malformed(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Ethos wants a string node there; ``0x10`` is an int node."""
        self.decide_with_local_reflection(repo, {**_PIVOT_BY_RMH, "author": "PLACE"})
        path = repo / ".punt-labs/ethos/missions" / CLOSED_MISSION / "contract.yaml"
        text = path.read_text()
        assert "author: PLACE" in text
        path.write_text(text.replace("author: PLACE", "author: 0x10"))
        scan = _scan(repo, CLOSED_MISSION)
        assert scan.missions == ()
        assert "author is not a string (got int)" in caplog.text

    def test_a_number_in_a_reflection_field_reads_as_its_text(self, repo: Path) -> None:
        """Yaml.v3 decodes a !!int scalar into a string field as its source text."""
        self.decide_with_local_reflection(repo, {**_PIVOT_BY_RMH, "author": "7"})
        self.corrupt_reflection(repo, "author", "7")
        scan = _scan(repo, CLOSED_MISSION)
        assert scan.errors == ()
        (_h1, first), _second = MissionMemorySync.requests(scan)
        assert "## Reflection signals" in first.content

    def test_an_unquoted_top_level_created_at_keeps_the_header_it_always_had(
        self, repo: Path
    ) -> None:
        """Existing filings carry PyYAML's datetime text; the key must not change."""
        self.write_contract_value(repo, "created_at", "2026-09-02T12:42:20Z")
        scan = _scan(repo, CLOSED_MISSION)
        assert scan.errors == ()
        (_h1, first), _second = MissionMemorySync.requests(scan)
        assert "created 2026-09-02 12:42:20+00:00)" in first.content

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
        sync = MissionMemorySync(
            daemon.client(), SyncOptions(admission=_SlowClock().admission())
        )
        outcome = sync.run(_scan(repo, CLOSED_MISSION))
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
        plant_repository(bare)
        outcome = MissionMemorySync.for_repo(bare, FakeDaemon().client(), SyncOptions())
        assert outcome.filed == ()
        assert outcome.errors == ()

    def test_for_repo_below_a_refused_git_entry_is_an_error(
        self, unpinned_root: Path
    ) -> None:
        """Ethos refuses there, so a clean 'filed 0' would hide the enclosing repo."""
        plant_repository(unpinned_root)
        (unpinned_root / ".punt-labs" / "ethos" / "missions").mkdir(parents=True)
        child = unpinned_root / "child"
        child.mkdir()
        (child / ".git").mkdir()
        outcome = MissionMemorySync.for_repo(
            child, FakeDaemon().client(), SyncOptions()
        )
        assert outcome.filed == ()
        assert len(outcome.errors) == 1
        assert str(child) in outcome.errors[0]

    def test_for_repo_without_a_tree_but_a_mission_id_is_an_error(
        self, tmp_path: Path
    ) -> None:
        """Asking for one mission where there is no tree at all is not 'filed 0'."""
        bare = tmp_path / "bare"
        bare.mkdir()
        plant_repository(bare)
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
        prose = repo_with_missions(repo.parent / "prose")
        TestInlineRoundDecisions.decide_with_local_reflection(prose, _PIVOT_BY_RMH)
        full = _first_closed_request(prose)
        _adopt_inline_decisions(repo, [_PIVOT_BY_RMH])
        decided = _first_closed_request(repo)
        assert "## Reflection signals" not in decided.content
        daemon = FakeDaemon({(full.collection, full.name): full.content})
        outcome = self._sync(daemon).run(_scan(repo, CLOSED_MISSION))
        assert full.name in outcome.skipped
        assert full.name not in [r["name"] for r in daemon.remembered]

    def test_a_decision_only_sync_keeps_a_full_local_reflection(
        self, repo: Path
    ) -> None:
        """A full reflection filed before decisions existed outranks the fallback."""
        local = _first_closed_request(repo_with_missions(repo.parent / "local"))
        assert FiledState.required(local.content).source == "reflection"
        _adopt_inline_decisions(repo, [_PIVOT_BY_RMH])
        daemon = FakeDaemon({(local.collection, local.name): local.content})
        outcome = self._sync(daemon).run(_scan(repo, CLOSED_MISSION))
        assert local.name in outcome.skipped
        assert local.name not in [r["name"] for r in daemon.remembered]

    def test_a_decision_only_filing_is_upgraded_by_the_reflection(
        self, repo: Path
    ) -> None:
        TestInlineRoundDecisions.decide_with_local_reflection(repo, _PIVOT_BY_RMH)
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

    def test_a_whole_filing_is_still_skipped(self, repo: Path) -> None:
        whole = _first_closed_request(repo)
        daemon = FakeDaemon({(whole.collection, whole.name): whole.content})
        outcome = self._sync(daemon).run(_scan(repo, CLOSED_MISSION))
        assert whole.name in outcome.skipped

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
        assert len(daemon.shown) == len(requests)  # one page-1 read per filed round
        assert {q["page"] for q in daemon.shown} == {"1"}

    def test_a_missing_later_page_never_aborts_the_lookup(self, repo: Path) -> None:
        """Only page 1 is read, so a lost later page is incomplete, not an error."""
        full = _first_closed_request(repo)
        key = (full.collection, full.name)
        daemon = FakeDaemon({key: full.content}, dropped={key: {2}})
        outcome = MissionMemorySync(daemon.client(), SyncOptions(force=True)).run(
            _scan(repo, CLOSED_MISSION)
        )
        assert outcome.errors == ()
        assert full.name in outcome.filed
        assert {q["page"] for q in daemon.shown} == {"1"}


class TestQueueFull:
    """A full ingest queue is waited out, not turned into a permanent error."""

    def test_a_round_refused_twice_is_filed_on_the_third_try(self, repo: Path) -> None:
        clock = _SlowClock()
        daemon = FakeDaemon(refusals=2)
        sync = MissionMemorySync(
            daemon.client(), SyncOptions(admission=clock.admission())
        )
        outcome = sync.run(_scan(repo, CLOSED_MISSION))
        assert outcome.errors == ()
        assert len(outcome.filed) == 2
        assert clock.delays == [0.5, 1.0]

    def test_a_queue_that_never_drains_is_an_error_after_the_deadline(
        self, repo: Path
    ) -> None:
        clock = _SlowClock()
        daemon = FakeDaemon(refusals=10**6)
        sync = MissionMemorySync(
            daemon.client(), SyncOptions(admission=clock.admission())
        )
        outcome = sync.run(_scan(repo, CLOSED_MISSION))
        assert outcome.filed == ()
        assert len(outcome.errors) == 2
        assert all("HTTP 503: ingest queue full" in e for e in outcome.errors)
        assert clock.now <= 2 * QueueAdmission.DEADLINE

    def test_a_queue_that_stays_full_stops_costing_a_wait_per_round(self) -> None:
        contract = Rounds.contract(status="closed", current_round=7)
        rounds = tuple(Rounds.full(n) for n in range(1, 7))
        scan = MissionScan(missions=(MissionRecord(contract, rounds),), errors=())
        clock = _SlowClock()
        daemon = FakeDaemon(refusals=10**6)
        sync = MissionMemorySync(
            daemon.client(), SyncOptions(admission=clock.admission())
        )
        outcome = sync.run(scan)
        assert len(outcome.errors) == 6
        assert clock.now <= RunHalt.MAX_FULL * QueueAdmission.DEADLINE


class TestDaemonRedactsTheStateLine:
    """A hostname that equals a state-line word is redacted by the daemon."""

    @staticmethod
    def _redacting(word: str) -> Callable[[str], str]:
        scrubber = Scrubber(ScrubConfig(local_hostname=word))
        return lambda text: scrubber.scrub(text)[0]

    @pytest.mark.parametrize("word", ["review", "digest", "source", "result"])
    def test_a_filing_and_a_rerun_settle(self, repo: Path, word: str) -> None:
        daemon = FakeDaemon(scrub=self._redacting(word))
        first = MissionMemorySync(daemon.client(), SyncOptions())
        assert first.run(_scan(repo, CLOSED_MISSION)).errors == ()
        written = len(daemon.remembered)
        assert "[REDACTED:hostname]" in next(iter(daemon.pages.values()))
        rerun = MissionMemorySync(daemon.client(), SyncOptions())
        outcome = rerun.run(_scan(repo, CLOSED_MISSION))
        assert outcome.errors == ()
        assert outcome.filed == ()
        assert len(daemon.remembered) == written

    def test_a_redacted_line_that_cannot_be_the_composed_one_is_refused(
        self, repo: Path
    ) -> None:
        full = _first_closed_request(repo)
        other = full.content.replace("review=full", "review=none")
        redacted = self._redacting("source")(other)
        daemon = FakeDaemon({(full.collection, full.name): redacted})
        outcome = MissionMemorySync(daemon.client(), SyncOptions()).run(
            _scan(repo, CLOSED_MISSION)
        )
        assert any("--force" in e for e in outcome.errors)


class TestUnencodableText:
    """Text that cannot be sent is one round's error, never the sync's."""

    @pytest.mark.parametrize("field", ["author", "reason"])
    def test_a_lone_surrogate_fails_its_round_and_the_rest_file(
        self, field: str
    ) -> None:
        contract = Rounds.contract(status="closed", current_round=3)
        bad = MissionRound(
            1, Rounds.result(1), Rounds.reflection(1, **{field: "\udcff"})
        )
        good = Rounds.full(2)
        scan = MissionScan(missions=(MissionRecord(contract, (bad, good)),), errors=())
        daemon = FakeDaemon()
        outcome = MissionMemorySync(daemon.client(), SyncOptions()).run(scan)
        bad_name = MissionMemoryComposer.document_name(contract, bad)
        good_name = MissionMemoryComposer.document_name(contract, good)
        assert outcome.filed == (good_name,)
        (error,) = outcome.errors
        assert error.startswith(f"{bad_name}: ")
        assert "UTF-8" in error
        assert [r["name"] for r in daemon.remembered] == [good_name]


class TestRejectedReflectionRounds:
    def test_a_round_with_only_a_rejected_reflection_is_still_filed(
        self, repo: Path
    ) -> None:
        """The reflection is refused, so the round files as never reflected."""
        mission = repo / ".punt-labs/ethos/missions" / CLOSED_MISSION
        results = yaml.safe_load((mission / "results.yaml").read_text())
        results["results"] = results["results"][:1]
        (mission / "results.yaml").write_text(dump_yaml(results))
        reflections = yaml.safe_load((mission / "reflections.yaml").read_text())
        late = {**reflections["reflections"][0], "round": 2}
        reflections["reflections"].append(late)
        (mission / "reflections.yaml").write_text(dump_yaml(reflections))
        TestInlineRoundDecisions.decide_with_local_reflection(repo, _PIVOT_BY_RMH)
        composed = MissionMemorySync.requests(_scan(repo, CLOSED_MISSION))
        names = [req.name for _h, req in composed]
        assert names == [
            "mission-quarry-m-2026-09-09-001-r1",
            "mission-quarry-m-2026-09-09-001-r2",
        ]
        second = composed[1][1].content
        assert "Evaluator reflection: never submitted" in second

    def test_a_round_filed_with_a_now_rejected_reflection_is_still_synced(
        self, repo: Path
    ) -> None:
        """No result, no decision: the round stays in the sync and keeps its filing."""
        mission = repo / ".punt-labs/ethos/missions" / CLOSED_MISSION
        results = yaml.safe_load((mission / "results.yaml").read_text())
        results["results"] = results["results"][:1]
        (mission / "results.yaml").write_text(dump_yaml(results))
        reflections = yaml.safe_load((mission / "reflections.yaml").read_text())
        late = {**reflections["reflections"][0], "round": 2}
        reflections["reflections"].append(late)
        (mission / "reflections.yaml").write_text(dump_yaml(reflections))
        _, filed_second = MissionMemorySync.requests(_scan(repo, CLOSED_MISSION))
        stored = filed_second[1]
        assert "## Reflection signals" in stored.content
        TestInlineRoundDecisions.decide_with_local_reflection(repo, _PIVOT_BY_RMH)
        daemon = FakeDaemon({(stored.collection, stored.name): stored.content})
        outcome = MissionMemorySync(daemon.client(), SyncOptions()).run(
            _scan(repo, CLOSED_MISSION)
        )
        assert stored.name in outcome.skipped
        assert stored.name not in [r["name"] for r in daemon.remembered]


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


def _composed_in(root: Path, *edits: Callable[[Path], None]) -> RememberRequest:
    """Return round 1 of the closed fixture as a checkout at *root* composes it."""
    checkout = repo_with_missions(root)
    for edit in edits:
        edit(checkout)
    return _first_closed_request(checkout)


def _decided(checkout: Path) -> None:
    MissionTree.decide(checkout, [PIVOT_BY_RMH], keep_prose=False)


def _decided_with_prose(checkout: Path) -> None:
    MissionTree.decide(checkout, [PIVOT_BY_RMH], keep_prose=True)


def _overruled(checkout: Path) -> None:
    MissionTree.decide(checkout, [CONTINUE_BY_DJB], keep_prose=True)


def _unreflected(checkout: Path) -> None:
    (MissionTree.directory(checkout) / "reflections.yaml").unlink()


def _resultless(checkout: Path) -> None:
    MissionTree.edit(checkout, "results", lambda rows: rows[1:])


_FULL_MARKER = (
    "Filed state: v1 result=yes review=none source=none digest=0000000000000000"
)


def _previous_release_body(header: str, *free_text: str) -> str:
    """Return a round memory as the release before the state line filed it."""
    lines = [
        header,
        "",
        "Worker verdict (self-assessed): pass, confidence 0.85",
        "Evaluator reflection: none — mission closed at round 2",
        *free_text,
        "",
        "## Worker report",
        "Design complete.",
    ]
    return "\n".join(lines) + "\n"


class TestFiledStateRefile:
    """A stored round is replaced only by what settles: no downgrade, no ping-pong."""

    @staticmethod
    def _run(repo: Path, daemon: FakeDaemon) -> MissionSyncOutcome:
        return MissionMemorySync(daemon.client(), SyncOptions()).run(
            _scan(repo, CLOSED_MISSION)
        )

    @staticmethod
    def _written(daemon: FakeDaemon, name: str) -> list[dict[str, object]]:
        return [r for r in daemon.remembered if r["name"] == name]

    def test_a_none_review_never_replaces_a_stored_decision(
        self, tmp_path: Path
    ) -> None:
        decided = _composed_in(tmp_path / "decided", _decided)
        bare = repo_with_missions(tmp_path / "bare")
        _unreflected(bare)
        daemon = FakeDaemon({(decided.collection, decided.name): decided.content})
        outcome = self._run(bare, daemon)
        assert decided.name in outcome.skipped
        assert self._written(daemon, decided.name) == []

    def test_a_none_review_never_replaces_a_stored_full_reflection(
        self, tmp_path: Path
    ) -> None:
        full = _composed_in(tmp_path / "full")
        bare = repo_with_missions(tmp_path / "bare")
        _unreflected(bare)
        daemon = FakeDaemon({(full.collection, full.name): full.content})
        outcome = self._run(bare, daemon)
        assert full.name in outcome.skipped

    def test_a_previous_release_filing_is_replaced_by_a_contract_decision(
        self, tmp_path: Path
    ) -> None:
        decided_repo = repo_with_missions(tmp_path / "decided")
        _decided(decided_repo)
        decided = _first_closed_request(decided_repo)
        header = decided.content.splitlines()[0]
        old = _previous_release_body(header)
        daemon = FakeDaemon({(decided.collection, decided.name): old})
        outcome = self._run(decided_repo, daemon)
        assert decided.name in outcome.filed
        (write,) = self._written(daemon, decided.name)
        assert write["overwrite"] is True
        assert write["content"] == decided.content

    def test_a_previous_release_filing_is_replaced_when_the_contract_refuses(
        self, tmp_path: Path
    ) -> None:
        """The local reflection is refused; the contract's decision is filed."""
        overruled_repo = repo_with_missions(tmp_path / "overruled")
        _overruled(overruled_repo)
        composed = _first_closed_request(overruled_repo)
        old = _previous_release_body(composed.content.splitlines()[0])
        daemon = FakeDaemon({(composed.collection, composed.name): old})
        outcome = self._run(overruled_repo, daemon)
        assert composed.name in outcome.filed

    def test_a_stale_reflection_never_restores_what_the_contract_refused(
        self, tmp_path: Path
    ) -> None:
        overruled = _composed_in(tmp_path / "current", _overruled)
        stale = repo_with_missions(tmp_path / "stale")
        daemon = FakeDaemon({(overruled.collection, overruled.name): overruled.content})
        outcome = self._run(stale, daemon)
        assert overruled.name in outcome.skipped
        assert self._written(daemon, overruled.name) == []

    def test_a_blank_reflection_author_is_a_sync_error(self, tmp_path: Path) -> None:
        """Ethos refuses a blank author (reflection.go:144); it is not filed."""
        checkout = repo_with_missions(tmp_path / "anon")
        MissionTree.edit(
            checkout,
            "reflections",
            lambda rows: [{**rows[0], "author": ""}],
        )
        scan = _scan(checkout, CLOSED_MISSION)
        assert len(scan.errors) == 1
        assert MissionMemorySync.requests(scan) == []

    @pytest.mark.parametrize(
        "reason",
        ["pivot, then stop", "pivot\n# Rethink the plan", "Filed review: none"],
    )
    def test_free_text_in_the_review_reads_back_as_unchanged(
        self, tmp_path: Path, reason: str
    ) -> None:
        def odd(checkout: Path) -> None:
            MissionTree.edit(
                checkout,
                "reflections",
                lambda rows: [{**rows[0], "reason": reason}],
            )

        composed = _composed_in(tmp_path / "odd", odd)
        daemon = FakeDaemon({(composed.collection, composed.name): composed.content})
        outcome = self._run(tmp_path / "odd", daemon)
        assert outcome.errors == ()
        assert composed.name in outcome.skipped

    def test_a_marker_in_old_free_text_is_corruption_not_an_old_filing(
        self, tmp_path: Path
    ) -> None:
        decided_repo = repo_with_missions(tmp_path / "decided")
        _decided(decided_repo)
        decided = _first_closed_request(decided_repo)
        old = _previous_release_body(
            decided.content.splitlines()[0],
            "Filed state: v1 result=yes review=full source=contract "
            "digest=0000000000000000",
        )
        daemon = FakeDaemon({(decided.collection, decided.name): old})
        outcome = self._run(decided_repo, daemon)
        assert decided.name not in outcome.filed
        assert any(e.startswith(f"{decided.name}: ") for e in outcome.errors)
        assert self._written(daemon, decided.name) == []

    def test_a_marker_in_a_review_never_corrupts_its_own_filing(
        self, tmp_path: Path
    ) -> None:
        def hostile(checkout: Path) -> None:
            MissionTree.edit(
                checkout,
                "reflections",
                lambda rows: [{**rows[0], "reason": f"pivot\n{_FULL_MARKER}"}],
            )

        composed = _composed_in(tmp_path / "hostile", hostile)
        assert FiledState.required(composed.content).review == "full"
        daemon = FakeDaemon({(composed.collection, composed.name): composed.content})
        outcome = self._run(tmp_path / "hostile", daemon)
        assert outcome.errors == ()
        assert composed.name in outcome.skipped

    def test_a_composer_bug_is_not_a_round_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken(cls: type[FiledState], body: str) -> FiledState:
            raise ValueError("composer bug")

        monkeypatch.setattr(FiledState, "required", classmethod(broken))
        full = _composed_in(tmp_path / "full")
        daemon = FakeDaemon({(full.collection, full.name): full.content})
        with pytest.raises(ValueError, match="composer bug"):
            self._run(tmp_path / "full", daemon)

    def test_an_unreadable_state_line_is_one_round_error(self, tmp_path: Path) -> None:
        first, second = (
            req
            for _h, req in MissionMemorySync.requests(
                _scan(repo_with_missions(tmp_path / "r"), CLOSED_MISSION)
            )
        )
        header = first.content.splitlines()[0]
        corrupt = f"{header}\nFiled state: v9 result=perhaps\n\nWorker verdict: none\n"
        daemon = FakeDaemon({(first.collection, first.name): corrupt})
        outcome = self._run(tmp_path / "r", daemon)
        assert len(outcome.errors) == 1
        assert outcome.errors[0].startswith(f"{first.name}: ")
        assert "--force" in outcome.errors[0]
        assert second.name in outcome.filed

    def test_a_late_result_is_filed(self, tmp_path: Path) -> None:
        early = _composed_in(tmp_path / "early", _resultless)
        assert "Worker verdict: none" in early.content
        later = repo_with_missions(tmp_path / "later")
        daemon = FakeDaemon({(early.collection, early.name): early.content})
        outcome = self._run(later, daemon)
        assert early.name in outcome.filed

    def test_a_partial_filing_holding_more_is_an_error_not_a_downgrade(
        self, tmp_path: Path
    ) -> None:
        full = _composed_in(tmp_path / "full", _decided_with_prose)
        thin = repo_with_missions(tmp_path / "thin")
        _decided(thin)
        key = (full.collection, full.name)
        daemon = FakeDaemon({key: full.content}, dropped={key: {2}})
        outcome = self._run(thin, daemon)
        assert full.name not in outcome.filed
        assert any(
            e.startswith(f"{full.name}: stored filing is partly indexed")
            for e in outcome.errors
        )
        assert self._written(daemon, full.name) == []

    def test_a_filing_without_its_first_page_is_an_error_without_force(
        self, tmp_path: Path
    ) -> None:
        full = _composed_in(tmp_path / "full")
        key = (full.collection, full.name)
        daemon = FakeDaemon({key: full.content}, dropped={key: {1}})
        outcome = self._run(tmp_path / "full", daemon)
        assert outcome.errors == (
            (
                f"{full.name}: first page not indexed yet; owner cannot be "
                "verified; rerun later or use --force"
            ),
        )
        assert self._written(daemon, full.name) == []

    def test_force_rewrites_a_filing_without_its_first_page(
        self, tmp_path: Path
    ) -> None:
        full = _composed_in(tmp_path / "full")
        key = (full.collection, full.name)
        daemon = FakeDaemon({key: full.content}, dropped={key: {1}})
        sync = MissionMemorySync(daemon.client(), SyncOptions(force=True))
        outcome = sync.run(_scan(tmp_path / "full", CLOSED_MISSION))
        assert outcome.errors == ()
        (write,) = self._written(daemon, full.name)
        assert write["overwrite"] is True

    def test_checkouts_settle_on_the_fullest_admitted_filing(
        self, tmp_path: Path
    ) -> None:
        """Contract-only, prose-holding and stale checkouts sync in turn."""
        prose = repo_with_missions(tmp_path / "prose")
        _decided_with_prose(prose)
        thin = repo_with_missions(tmp_path / "thin")
        _decided(thin)
        stale = repo_with_missions(tmp_path / "stale")
        fullest, thinner = _first_closed_request(prose), _first_closed_request(thin)
        daemon = FakeDaemon()
        for checkout in (thin, prose, thin, stale, prose, thin, stale):
            self._run_and_store(checkout, daemon)
        assert daemon.pages[(fullest.collection, fullest.name)] == fullest.content
        writes = [r["content"] for r in self._written(daemon, fullest.name)]
        assert writes == [thinner.content, fullest.content]

    def _run_and_store(self, checkout: Path, daemon: FakeDaemon) -> None:
        """Sync *checkout*, then store what it wrote, as the daemon would."""
        before = len(daemon.remembered)
        outcome = self._run(checkout, daemon)
        assert outcome.errors == ()
        for request in daemon.remembered[before:]:
            key = (str(request["collection"]), str(request["name"]))
            daemon.pages[key] = str(request["content"])


def _reflected_by(author: str, recommendation: str) -> Callable[[Path], None]:
    """Return an edit that makes round 1's local reflection say something else."""

    def edit(checkout: Path) -> None:
        def change(rows: list[dict[str, object]]) -> list[dict[str, object]]:
            first = {**rows[0], "author": author, "recommendation": recommendation}
            return [first, *rows[1:]]

        MissionTree.edit(checkout, "reflections", change)

    return edit


class TestCheckoutsThatDisagree:
    """Checkouts whose records differ settle on one filing, or say they cannot."""

    @staticmethod
    def _sync(
        repo: Path, daemon: FakeDaemon, *, force: bool = False
    ) -> MissionSyncOutcome:
        sync = MissionMemorySync(daemon.client(), SyncOptions(force=force))
        outcome = sync.run(_scan(repo, CLOSED_MISSION))
        for request in daemon.remembered:
            key = (str(request["collection"]), str(request["name"]))
            daemon.pages[key] = str(request["content"])
        return outcome

    def test_two_local_reflections_settle_on_the_first_filed(
        self, tmp_path: Path
    ) -> None:
        one = repo_with_missions(tmp_path / "one")
        two = repo_with_missions(tmp_path / "two")
        _reflected_by("gvr", "pivot")(two)
        first = _first_closed_request(one)
        daemon = FakeDaemon()
        outcomes = [self._sync(c, daemon) for c in (one, two, one, two)]
        assert all(o.errors == () for o in outcomes)
        assert daemon.pages[(first.collection, first.name)] == first.content
        assert len(daemon.remembered) == 2  # one filing per round, never a swap

    def test_two_contract_decisions_never_overwrite_each_other(
        self, tmp_path: Path
    ) -> None:
        ours = _composed_in(tmp_path / "ours", _decided_with_prose)
        theirs = repo_with_missions(tmp_path / "theirs")
        _overruled(theirs)
        daemon = FakeDaemon({(ours.collection, ours.name): ours.content})
        outcome = self._sync(theirs, daemon)
        assert (
            f"{ours.name}: stored contract decision differs from this checkout's "
            "contract; pull the latest contract or rerun with --force"
        ) in outcome.errors
        assert daemon.pages[(ours.collection, ours.name)] == ours.content
        assert not [r for r in daemon.remembered if r["name"] == ours.name]

    def test_force_rewrites_over_a_contract_conflict(self, tmp_path: Path) -> None:
        ours = _composed_in(tmp_path / "ours", _decided_with_prose)
        theirs = repo_with_missions(tmp_path / "theirs")
        _overruled(theirs)
        daemon = FakeDaemon({(ours.collection, ours.name): ours.content})
        outcome = self._sync(theirs, daemon, force=True)
        assert ours.name in outcome.filed

    def test_a_result_is_not_traded_for_a_contract_decision_without_one(
        self, tmp_path: Path
    ) -> None:
        local = _composed_in(tmp_path / "local")
        assert FiledState.required(local.content).has_result
        resultless = repo_with_missions(tmp_path / "resultless")
        MissionTree.decide(resultless, [CONTINUE_BY_DJB], keep_prose=False)
        _resultless(resultless)
        daemon = FakeDaemon({(local.collection, local.name): local.content})
        outcome = self._sync(resultless, daemon)
        assert any(
            e.startswith(
                f"{local.name}: the contract decision changed but this "
                "checkout lacks the worker result"
            )
            for e in outcome.errors
        )
        assert daemon.pages[(local.collection, local.name)] == local.content

    def test_a_contract_body_without_a_result_keeps_the_stored_result(
        self, tmp_path: Path
    ) -> None:
        full = _composed_in(tmp_path / "full", _decided)
        resultless = repo_with_missions(tmp_path / "resultless")
        _decided(resultless)
        _resultless(resultless)
        daemon = FakeDaemon({(full.collection, full.name): full.content})
        outcome = self._sync(resultless, daemon)
        assert outcome.errors == ()
        assert full.name in outcome.skipped

    @staticmethod
    def _legacy_full_reflection(repo: Path) -> tuple[RememberRequest, str]:
        """Return round 1's request and its body as the earlier release filed it."""
        request = _first_closed_request(repo)
        header = request.content.splitlines()[0]
        body = _previous_release_body(
            header, "Filed review: full reflection by claude, continue"
        )
        return request, body.replace(
            "Evaluator reflection: none — mission closed at round 2\n", ""
        )

    def test_a_contract_decision_replaces_a_legacy_full_reflection(
        self, tmp_path: Path
    ) -> None:
        decided = repo_with_missions(tmp_path / "decided")
        _decided(decided)
        request, legacy = self._legacy_full_reflection(decided)
        daemon = FakeDaemon({(request.collection, request.name): legacy})
        outcome = self._sync(decided, daemon)
        assert request.name in outcome.filed

    def test_no_review_does_not_replace_a_legacy_full_reflection(
        self, tmp_path: Path
    ) -> None:
        bare = repo_with_missions(tmp_path / "bare")
        _unreflected(bare)
        request, legacy = self._legacy_full_reflection(bare)
        daemon = FakeDaemon({(request.collection, request.name): legacy})
        outcome = self._sync(bare, daemon)
        assert request.name in outcome.skipped
        assert not [r for r in daemon.remembered if r["name"] == request.name]
