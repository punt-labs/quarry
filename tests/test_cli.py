"""CLI param-parity and field-emission tests (bug class 3), driven end-to-end.

Every data command is a pure ``QuarryClient`` call, so these tests inject a
recording transport (via ``TargetResolver.connect``) and assert that every
parameter the CLI encodes reaches the daemon request, and that the emitted JSON
carries the wire model's field names.  A recording transport — rather than mocks
— keeps the request/response shape exactly what the real transport would carry.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Self, final
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from quarry.__main__ import app
from quarry.api import HealthResponse, RegistrationInfo, RegistrationList
from quarry.api.health import MemoryHealth
from quarry.client import (
    HttpError,
    QuarryClient,
    QuarryConnectionError,
    TargetResolver,
)
from quarry.client.transport import Response

if TYPE_CHECKING:
    from typer.testing import Result

runner = CliRunner()

# Canned 2xx bodies keyed by (method, path-without-query). Each satisfies the
# quarry.api response model the client parses for that route.
_BODIES: dict[tuple[str, str], dict[str, object]] = {
    ("GET", "/v1/search"): {"query": "q", "total_results": 0, "results": []},
    ("GET", "/v1/documents"): {"total_documents": 0, "documents": []},
    ("GET", "/v1/collections"): {"total_collections": 0, "collections": []},
    ("GET", "/v1/databases"): {"total_databases": 0, "databases": []},
    ("GET", "/v1/registrations"): {"total_registrations": 0, "registrations": []},
    ("DELETE", "/v1/documents"): {"task_id": "t", "status": "accepted"},
    ("DELETE", "/v1/collections"): {"task_id": "t", "status": "accepted"},
    ("DELETE", "/v1/registrations"): {
        "task_id": "t",
        "status": "accepted",
        "removed": 2,
    },
    ("POST", "/v1/remember"): {"task_id": "t", "status": "accepted"},
    ("POST", "/v1/ingest"): {"task_id": "t", "status": "accepted"},
    ("POST", "/v1/learn"): {"task_id": "t", "status": "accepted"},
    ("POST", "/v1/sync"): {"task_id": "t", "status": "accepted"},
    ("POST", "/v1/registrations"): {"task_id": "t", "status": "accepted"},
    ("POST", "/v1/optimize"): {"task_id": "t", "status": "accepted"},
    ("POST", "/v1/backfill-sessions"): {"task_id": "t", "status": "accepted"},
}


@final
class RecordingTransport:
    """Records each request and replays a canned body for its route."""

    __slots__ = ("requests",)

    requests: list[tuple[str, str, dict[str, str], dict[str, object]]]

    def __new__(cls) -> Self:
        self = super().__new__(cls)
        self.requests = []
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
        self.requests.append((method, base, dict(params or {}), dict(json_body or {})))
        if base == "/v1/show":
            return Response(200, self._show_body(params))
        return Response(200, _BODIES.get((method, base), {}))

    @staticmethod
    def _show_body(params: Mapping[str, str] | None) -> dict[str, object]:
        if params and "page" in params:
            return {"document_name": "d", "page_number": 1, "text": "hello"}
        return {
            "document_name": "d",
            "document_path": "/d",
            "collection": "c",
            "total_pages": 1,
            "chunk_count": 1,
            "indexed_pages": 1,
            "ingestion_timestamp": "2026-01-01",
        }

    def params_for(self, method: str, base: str) -> dict[str, str]:
        for m, b, params, _body in self.requests:
            if m == method and b == base:
                return params
        raise AssertionError(f"no {method} {base} request recorded")

    def body_for(self, method: str, base: str) -> dict[str, object]:
        for m, b, _params, body in self.requests:
            if m == method and b == base:
                return body
        raise AssertionError(f"no {method} {base} request recorded")


@pytest.fixture
def transport() -> Iterator[RecordingTransport]:
    """Patch the CLI's client factory to a QuarryClient over a recorder.

    Patches ``TargetResolver.connect`` — the plumbing's actual factory — so the
    command never runs ``resolve()`` and never depends on a live daemon. Patching
    ``QuarryClient.connect`` would leave tier-3 loopback resolution running first,
    making the test pass only where a real quarryd is up (a false green in CI).
    """
    recorder = RecordingTransport()
    with patch.object(TargetResolver, "connect", return_value=QuarryClient(recorder)):
        yield recorder


def _run(args: list[str]) -> object:
    result = runner.invoke(app, ["--json", *args])
    assert result.exit_code == 0, result.output
    return json.loads(result.output) if result.output.strip() else None


class TestFindParamParity:
    def test_every_filter_reaches_the_daemon_query(
        self, transport: RecordingTransport
    ) -> None:
        _run(
            [
                "find",
                "hello",
                "--limit",
                "7",
                "--collection",
                "col",
                "--document",
                "doc",
                "--page-type",
                "code",
                "--source-format",
                ".py",
                "--agent-handle",
                "rmh",
                "--memory-type",
                "fact",
            ]
        )
        params = transport.params_for("GET", "/v1/search")
        # ``q`` is the serialization alias for the query; every filter is present.
        assert params["q"] == "hello"
        assert params["limit"] == "7"
        for key in (
            "collection",
            "document",
            "page_type",
            "source_format",
            "agent_handle",
            "memory_type",
        ):
            assert key in params, f"filter {key} did not reach the daemon"

    def test_empty_filters_are_dropped(self, transport: RecordingTransport) -> None:
        """Every optional filter is dropped when blank; ``surface`` is not
        optional -- the CLI always stamps its own provenance (DES-056)."""
        _run(["find", "hello"])
        params = transport.params_for("GET", "/v1/search")
        assert params == {"q": "hello", "surface": "cli"}


class TestShow:
    def test_page_param_reaches_daemon(self, transport: RecordingTransport) -> None:
        data = _run(["show", "mydoc", "--page", "2", "--collection", "c"])
        params = transport.params_for("GET", "/v1/show")
        assert params["document"] == "mydoc"
        assert params["page"] == "2"
        assert params["collection"] == "c"
        assert isinstance(data, dict)
        assert set(data) == {"document_name", "page_number", "text"}

    def test_document_metadata_fields(self, transport: RecordingTransport) -> None:
        data = _run(["show", "mydoc"])
        assert "page" not in transport.params_for("GET", "/v1/show")
        assert isinstance(data, dict)
        assert "document_path" in data


class TestListFieldParity:
    def test_documents_route(self, transport: RecordingTransport) -> None:
        _run(["list", "documents", "--collection", "c"])
        assert transport.params_for("GET", "/v1/documents")["collection"] == "c"


class TestCliAgainstRealDaemon:
    """The CLI driven end-to-end against the REAL daemon handlers, in-process.

    Proof of the hermetic ASGI daemon fixture (DES-031): patch the client
    factory to the in-process daemon and each command runs through its real
    ``/v1`` route on a real (empty) LanceDB — no live ``quarryd``, no ONNX. These
    migrate the ``list collections/registrations/databases`` route checks off the
    canned-body ``RecordingTransport`` (which replayed a fixed body and so could
    not catch a handler that stopped returning the empty shape) onto the real
    handler, and add the ``status`` and ``find`` read paths for good measure.
    """

    @pytest.fixture
    def real_daemon(self, asgi_daemon: QuarryClient) -> Iterator[None]:
        """Point the CLI's client factory at the in-process daemon."""
        with patch.object(TargetResolver, "connect", return_value=asgi_daemon):
            yield

    @pytest.mark.usefixtures("real_daemon")
    def test_list_collections_empty(self) -> None:
        assert _run(["list", "collections"]) == []

    @pytest.mark.usefixtures("real_daemon")
    def test_list_registrations_empty(self) -> None:
        assert _run(["list", "registrations"]) == []

    @pytest.mark.usefixtures("real_daemon")
    def test_list_databases_reports_the_single_fixed_db(self) -> None:
        data = _run(["list", "databases"])
        assert isinstance(data, list)
        assert len(data) == 1
        assert data[0]["document_count"] == 0

    @pytest.mark.usefixtures("real_daemon")
    def test_status_reports_empty_database(self) -> None:
        data = _run(["status"])
        assert isinstance(data, dict)
        assert data["document_count"] == 0
        assert data["collection_count"] == 0
        assert data["chunk_count"] == 0

    @pytest.mark.usefixtures("real_daemon")
    def test_find_returns_no_results_on_empty_index(self) -> None:
        assert _run(["find", "anything"]) == []


class TestDelete:
    def test_document_params_and_task_id(self, transport: RecordingTransport) -> None:
        # Delete is fire-and-forget (DES-001): the filters reach the daemon and
        # the emitted body is the 202 acceptance — task_id, no awaited count.
        data = _run(["delete", "mydoc", "--collection", "c"])
        params = transport.params_for("DELETE", "/v1/documents")
        assert params["name"] == "mydoc"
        assert params["collection"] == "c"
        assert isinstance(data, dict)
        assert data["task_id"] == "t"
        assert data["status"] == "accepted"

    def test_collection_route(self, transport: RecordingTransport) -> None:
        _run(["delete", "mycol", "--type", "collection"])
        assert transport.params_for("DELETE", "/v1/collections")["name"] == "mycol"


class TestRememberCollectionSentinel:
    """CLI ``remember`` sends ``collection=""`` unless the caller overrides.

    Bug-class-3 parity: the daemon's ``_remember_job`` owns the routing rule,
    so every surface must send the empty sentinel by default. An explicit
    ``--collection`` still passes through verbatim.
    """

    def test_default_collection_is_empty_on_wire(
        self, transport: RecordingTransport
    ) -> None:
        result = runner.invoke(
            app,
            ["--json", "remember", "--name", "note.md", "--agent-handle", "rmh"],
            input="body",
        )
        assert result.exit_code == 0, result.output
        body = transport.body_for("POST", "/v1/remember")
        assert body["collection"] == ""
        assert body["agent_handle"] == "rmh"

    def test_explicit_collection_forwarded_verbatim(
        self, transport: RecordingTransport
    ) -> None:
        result = runner.invoke(
            app,
            [
                "--json",
                "remember",
                "--name",
                "note.md",
                "--collection",
                "notes",
                "--agent-handle",
                "rmh",
            ],
            input="body",
        )
        assert result.exit_code == 0, result.output
        assert transport.body_for("POST", "/v1/remember")["collection"] == "notes"

    def test_memory_type_reaches_the_wire_unchanged(
        self, transport: RecordingTransport
    ) -> None:
        """The CLI never rewrites ``--memory-type``; the daemon owns validation."""
        result = runner.invoke(
            app,
            ["--json", "remember", "--name", "n.md", "--memory-type", "procedure"],
            input="body",
        )
        assert result.exit_code == 0, result.output
        assert transport.body_for("POST", "/v1/remember")["memory_type"] == "procedure"

    def test_memory_type_help_names_the_vocabulary(self) -> None:
        """The help text is derived from ``MemoryType``, so it lists all four."""
        result = runner.invoke(app, ["remember", "--help"])
        assert result.exit_code == 0, result.output
        for value in ("fact", "observation", "opinion", "procedure"):
            assert value in result.output


class TestIngestHelp:
    def test_overwrite_help_says_a_stored_url_is_skipped_without_it(self) -> None:
        result = runner.invoke(app, ["ingest", "--help"])
        assert result.exit_code == 0, result.output
        assert "else skip it" in " ".join(result.output.split())


class TestLearn:
    """CLI ``learn`` param parity (bug class 3) -- shape matches C2's ratified
    signature: lesson positional, --topic/--name trailing, no --agent-handle
    or --overwrite (learn's collection routing and naming are always
    daemon-owned)."""

    def test_sends_expected_body(self, transport: RecordingTransport) -> None:
        result = runner.invoke(app, ["--json", "learn", "always run make check"])
        assert result.exit_code == 0, result.output
        body = transport.body_for("POST", "/v1/learn")
        assert body["lesson"] == "always run make check"
        assert body["topic"] == ""
        assert body["name"] == ""

    def test_topic_and_name_map_through(self, transport: RecordingTransport) -> None:
        result = runner.invoke(
            app,
            [
                "--json",
                "learn",
                "always run make check",
                "--topic",
                "testing",
                "--name",
                "auth-gotcha",
            ],
        )
        assert result.exit_code == 0, result.output
        body = transport.body_for("POST", "/v1/learn")
        assert body["topic"] == "testing"
        assert body["name"] == "auth-gotcha"

    def test_no_agent_handle_or_overwrite_flags(self) -> None:
        result = runner.invoke(app, ["learn", "--help"])
        assert result.exit_code == 0, result.output
        assert "--agent-handle" not in result.output
        assert "--overwrite" not in result.output


class TestSyncRegisterDeregister:
    def test_register_sends_resolved_dir(
        self, transport: RecordingTransport, tmp_path: Path
    ) -> None:
        _run(["register", str(tmp_path), "--collection", "c"])
        body = transport.body_for("POST", "/v1/registrations")
        assert body["collection"] == "c"
        assert body["directory"]  # an absolute resolved path

    def test_register_root_dir_uses_nonempty_collection(
        self, transport: RecordingTransport
    ) -> None:
        # A filesystem-root path has an empty leaf; register must fall back to a
        # non-empty collection name ("root"), never dispatch an empty one.
        _run(["register", "/"])
        body = transport.body_for("POST", "/v1/registrations")
        assert body["collection"] == "root"

    def test_register_default_name_is_the_sanitized_leaf(
        self, transport: RecordingTransport, tmp_path: Path
    ) -> None:
        directory = tmp_path / "My Notes"
        directory.mkdir()
        _run(["register", str(directory)])
        body = transport.body_for("POST", "/v1/registrations")
        assert body["collection"] == "My-Notes"

    def test_deregister_encodes_params_and_dispatches(
        self, transport: RecordingTransport
    ) -> None:
        # Deregister is fire-and-forget: the daemon reports ``removed``
        # synchronously and queues the chunk purge as a task. The emitted body is
        # the 202 acceptance (task_id + removed) — no awaited deleted-chunk count.
        data = _run(["deregister", "mycol", "--keep-data"])
        params = transport.params_for("DELETE", "/v1/registrations")
        assert params["collection"] == "mycol"
        assert params["keep_data"] == "true"
        assert isinstance(data, dict)
        assert data["task_id"] == "t"
        assert data["removed"] == 2
        assert data["status"] == "accepted"

    def test_sync_posts(self, transport: RecordingTransport) -> None:
        _run(["sync"])
        transport.body_for("POST", "/v1/sync")


def test_implicit_purge_does_not_target_covering_opted_out_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = tmp_path / "child"
    marker = child / ".punt-labs/local/quarry/enabled"
    marker.parent.mkdir(parents=True)
    marker.touch()
    opt_out = tmp_path / ".punt-labs/quarry/opt-out"
    opt_out.parent.mkdir(parents=True)
    opt_out.touch()
    client = MagicMock()
    client.list_registrations.return_value = RegistrationList(
        total_registrations=1,
        registrations=[
            RegistrationInfo(
                collection="parent",
                directory=str(tmp_path),
                registered_at="2026-01-01",
            )
        ],
    )
    monkeypatch.chdir(child)
    with patch.object(TargetResolver, "connect", return_value=client):
        result = runner.invoke(app, ["disable", "--purge"])
    assert result.exit_code == 0, result.output
    client.deregister.assert_not_called()
    client.delete_collection.assert_not_called()
    assert not marker.exists()
    assert opt_out.exists()


@pytest.mark.parametrize("directory", [[], ["."]], ids=["implicit", "explicit-dot"])
def test_purge_targets_enabled_checkout_only_when_directory_is_implicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory: list[str]
) -> None:
    child = tmp_path / "child"
    child.mkdir()
    marker = tmp_path / ".punt-labs/local/quarry/enabled"
    marker.parent.mkdir(parents=True)
    marker.touch()
    client = MagicMock()
    client.list_registrations.return_value = RegistrationList(
        total_registrations=1,
        registrations=[
            RegistrationInfo(
                collection="parent",
                directory=str(tmp_path),
                registered_at="2026-01-01",
            )
        ],
    )
    monkeypatch.chdir(child)
    with patch.object(TargetResolver, "connect", return_value=client):
        result = runner.invoke(app, ["disable", "--purge", *directory])
    assert result.exit_code == 0, result.output
    if directory:
        client.deregister.assert_not_called()
        client.delete_collection.assert_not_called()
        assert marker.exists()
        return
    client.deregister.assert_called_once()
    assert client.deregister.call_args.args[0].collection == "parent"
    assert not client.deregister.call_args.args[0].keep_data
    assert not marker.exists()


class TestStatus:
    @pytest.mark.parametrize(
        "options", [["--json"], [], ["--quiet"]], ids=["json", "text", "quiet"]
    )
    def test_status_route_and_durable_success(
        self,
        transport: RecordingTransport,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        options: list[str],
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        marker = tmp_path / ".punt-labs/quarry/enabled"
        marker.parent.mkdir(parents=True)
        marker.touch()
        activation = f"Quarry on: project enabled ({marker})"
        with patch.object(
            RecordingTransport,
            "request",
            _status_request,
        ):
            result = runner.invoke(app, [*options, "status"])
        assert result.exit_code == 0, result.output
        assert transport.requests == [("GET", "/v1/status", {}, {})]
        if "--json" in options:
            assert json.loads(result.stdout) == {
                "document_count": 0,
                "collection_count": 0,
                "chunk_count": 0,
                "registered_directories": 0,
                "database_path": "/synthetic-private-db",
                "embedding_model": "synthetic-private-model",
                "provider": "cpu",
                "embedding_dimension": 768,
                "disk_bytes": None,
                "live_bytes": None,
                "free_disk_bytes": None,
                "enablement": activation,
            }
        else:
            assert result.stdout == (
                "▶  quarry status\n"
                "   Documents:      0\n"
                "   Collections:    0\n"
                "   Chunks:         0\n"
                "   Directories:    0\n"
                "   Database:       /synthetic-private-db\n"
                "   Table size:     on disk unmeasured, live unmeasured\n"
                "   Free disk:      free unmeasured\n"
                "   Model:          synthetic-private-model\n"
                "   Provider:       cpu\n"
                f"{activation}\n"
            )
        assert result.stderr == ""
        log = (tmp_path / ".punt-labs/quarry/logs/quarry.log").read_text(
            encoding="utf-8"
        )
        assert [
            line.partition(" [")[2]
            for line in log.splitlines()
            if "CLI operation status succeeded" in line
        ] == ["INFO] quarry.cli_sync: CLI operation status succeeded"]
        assert "synthetic-private-" not in log
        assert str(tmp_path) not in log

    def test_status_does_not_log_success_if_output_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        client = MagicMock()
        client.status.return_value.model_dump.return_value = {}
        with (
            patch.object(TargetResolver, "connect", return_value=client),
            patch("quarry.__main__.json.dump", side_effect=BrokenPipeError("closed")),
        ):
            result = runner.invoke(app, ["--json", "status"])
        assert result.exit_code == 1
        assert "Error: closed" in result.stderr
        log = (tmp_path / ".punt-labs/quarry/logs/quarry.log").read_text(
            encoding="utf-8"
        )
        assert "Command _status failed" in log
        assert "CLI operation status succeeded" not in log


class TestMaintenance:
    def test_optimize_sends_force(self, transport: RecordingTransport) -> None:
        _run(["optimize", "--force"])
        assert transport.body_for("POST", "/v1/optimize")["force"] is True

    def test_backfill_forwards_limit(self, transport: RecordingTransport) -> None:
        _run(["backfill-sessions", "--limit", "42", "--collection", "c"])
        body = transport.body_for("POST", "/v1/backfill-sessions")
        assert body["limit"] == 42
        assert body["collection"] == "c"


class TestRemoteList:
    def test_shows_resolved_env_target_not_stale_toml(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # With QUARRY_URL set, `remote list` must display the ACTUAL resolved
        # target (env-first, like data commands), not a stale quarry.toml url.
        monkeypatch.setenv("QUARRY_URL", "wss://env.example:9000")
        monkeypatch.delenv("QUARRY_TOKEN", raising=False)
        monkeypatch.delenv("QUARRY_CA_CERT", raising=False)
        result = runner.invoke(app, ["remote", "list"])
        assert result.exit_code == 0, result.output
        assert "wss://env.example:9000" in result.output

    @pytest.mark.parametrize(
        ("memory", "line"),
        [
            (
                MemoryHealth(kind="rss_swap", unit="bytes", value=412 << 20),
                "RSS+swap: 412 MB",
            ),
            (None, "memory: not reported by this daemon"),
        ],
    )
    def test_ping_states_the_daemon_memory(
        self,
        monkeypatch: pytest.MonkeyPatch,
        memory: MemoryHealth | None,
        line: str,
    ) -> None:
        monkeypatch.setenv("QUARRY_URL", "wss://env.example:9000")
        client = MagicMock()
        client.health.return_value = HealthResponse(
            status="ok",
            uptime_seconds=1.0,
            state="ready",
            api_version="1",
            quarry_version="2.0.0",
            memory=memory,
        )
        with patch.object(TargetResolver, "connect", return_value=client):
            result = runner.invoke(app, ["remote", "list", "--ping"])
        assert result.exit_code == 0, result.output
        assert line in result.output

    @pytest.mark.parametrize(
        "memory",
        [
            {"kind": "rss_swap", "unit": "bytes"},
            {
                "kind": "rss_swap",
                "unit": "bytes",
                "value": 1,
                "unavailable_reason": "x",
            },
        ],
    )
    def test_ping_rejects_a_contradictory_memory_reading_cleanly(
        self, monkeypatch: pytest.MonkeyPatch, memory: dict[str, object]
    ) -> None:
        monkeypatch.setenv("QUARRY_URL", "wss://env.example:9000")
        body: dict[str, object] = {
            "status": "ok",
            "uptime_seconds": 1.0,
            "state": "ready",
            "api_version": "1",
            "quarry_version": "2.0.0",
            "memory": memory,
        }
        http = MagicMock()
        http.request.return_value = Response(200, body)
        with patch.object(TargetResolver, "connect", return_value=QuarryClient(http)):
            result = runner.invoke(app, ["remote", "list", "--ping"])
        assert result.exit_code == 1, result.output
        assert "Malformed response from remote server" in result.output
        assert "exactly one of" in result.output
        assert "Traceback" not in result.output


class TestConfigErrorRendersCleanly:
    def test_hostless_env_url_exits_1_without_traceback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A bad QUARRY_URL is an EXPECTED operator mistake: ClientConfigError is a
        # QuarryError, so _cli_errors renders a clean message + exit 1 — never a
        # stack-trace dump through the generic-exception path.
        monkeypatch.setenv("QUARRY_URL", "ws://:9000")
        monkeypatch.delenv("QUARRY_TOKEN", raising=False)
        result = runner.invoke(app, ["status"])
        assert result.exit_code == 1, result.output
        assert "no host" in result.output
        assert "Traceback" not in result.output


class TestAutostartHintGating:
    def test_loopback_failure_shows_hint(self) -> None:
        down = QuarryConnectionError("quarryd is not running", "127.0.0.1")
        with patch.object(TargetResolver, "connect", side_effect=down):
            result = runner.invoke(app, ["status"])
        assert result.exit_code == 1
        assert "If quarryd is not running" in result.output

    def test_remote_failure_logs_no_target_or_exception_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        down = QuarryConnectionError(
            "Cannot reach remote quarry server: synthetic-detail",
            "https://remote.example:9000/synthetic-path",
        )
        with patch.object(TargetResolver, "connect", side_effect=down):
            result = runner.invoke(app, ["status"])
        assert result.exit_code == 1
        assert "If quarryd is not running" not in result.output
        assert "synthetic-detail" in result.stderr
        assert "CLI operation status failed" not in result.stderr
        log = (tmp_path / ".punt-labs/quarry/logs/quarry.log").read_text(
            encoding="utf-8"
        )
        assert (
            log.count("CLI operation status failed: could not connect to remote") == 1
        )
        assert "synthetic-detail" not in log
        assert "remote.example" not in log
        assert "synthetic-path" not in log
        assert "Traceback" not in log
        assert "CLI operation status succeeded" not in log

    @pytest.mark.parametrize("options", [[], ["--quiet"]], ids=["default", "quiet"])
    def test_daemon_down_writes_durable_failure(
        self, tmp_path: Path, options: list[str]
    ) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "quarry", *options, "status"],
            env={"HOME": str(tmp_path), "NO_COLOR": "1"},
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert result.returncode == 1, result.stderr
        assert result.stdout == ""
        assert "quarryd is not running" in result.stderr
        assert "CLI operation status failed" not in result.stderr
        log = (tmp_path / ".punt-labs/quarry/logs/quarry.log").read_text(
            encoding="utf-8"
        )
        assert (
            log.count(
                "[INFO] quarry.cli_errors: CLI operation status failed: "
                "could not connect to local Quarry daemon"
            )
            == 1
        )
        assert str(tmp_path) not in log
        assert "Traceback" not in log
        assert "CLI operation status succeeded" not in log


class TestConflictSurfacesRunningTaskId:
    def test_409_exits_0_and_surfaces_task_id(self) -> None:
        # 409 = a singleton task is already running. It exits 0 (not an error) and
        # surfaces the running task's id in both --json and text, so an operator
        # can poll/track it — the id must not be dropped.
        conflict = HttpError("sync already in progress", 409, "sync-abc123")
        client = MagicMock()
        client.sync.side_effect = conflict

        with patch.object(TargetResolver, "connect", return_value=client):
            json_result = runner.invoke(app, ["--json", "sync"])
        assert json_result.exit_code == 0, json_result.output
        data = json.loads(json_result.stdout)
        assert data == {"task_id": "sync-abc123", "status": "in_progress"}

        with patch.object(TargetResolver, "connect", return_value=client):
            text_result = runner.invoke(app, ["sync"])
        assert text_result.exit_code == 0, text_result.output
        assert "sync-abc123" in text_result.stdout


class TestTaskCommandsAreFireAndForget:
    """Every task-dispatching command exits 0 on the 202 with the task id.

    DES-001: side-effect commands return the optimistic acceptance immediately;
    a 4xx rejection still raises (→ exit 1) because the daemon validates before
    the 202.  Awaiting completion is the opt-in ``--wait`` path, not the default.
    """

    def test_sync_emits_accepted_task_id(self, transport: RecordingTransport) -> None:
        data = _run(["sync"])
        transport.body_for("POST", "/v1/sync")
        assert isinstance(data, dict)
        assert data == {"task_id": "t", "status": "accepted"}

    def test_optimize_emits_accepted_task_id(
        self, transport: RecordingTransport
    ) -> None:
        data = _run(["optimize"])
        assert isinstance(data, dict)
        assert data["task_id"] == "t"

    def test_backfill_emits_accepted_task_id(
        self, transport: RecordingTransport
    ) -> None:
        data = _run(["backfill-sessions"])
        assert isinstance(data, dict)
        assert data["task_id"] == "t"


def _status_request(
    self: RecordingTransport,
    method: str,
    path: str,
    *,
    params: Mapping[str, str] | None = None,
    json_body: Mapping[str, object] | None = None,
    timeout: float | None = None,
) -> Response:
    """A status-route override returning a full StatusResponse body."""
    self.requests.append((method, path.split("?")[0], dict(params or {}), {}))
    return Response(
        200,
        {
            "document_count": 0,
            "collection_count": 0,
            "chunk_count": 0,
            "registered_directories": 0,
            "database_path": "/synthetic-private-db",
            "embedding_model": "synthetic-private-model",
            "provider": "cpu",
            "embedding_dimension": 768,
        },
    )


class TestMcpCommand:
    """``quarry mcp`` is the only launcher, so it owns the server's logging."""

    def test_configures_mcp_role_before_serving(self) -> None:
        calls: list[str] = []
        with (
            patch(
                "quarry.logging_config.configure_logging",
                side_effect=lambda _tool, role, **_: calls.append(str(role)),
            ),
            patch("quarry.mcp_server.McpTools.run_stdio") as serve,
        ):
            result = runner.invoke(app, ["mcp"])
        assert result.exit_code == 0, result.output
        assert calls == ["mcp"]
        serve.assert_called_once()


class TestNonUtf8Input:
    """Binary input is refused with one clean line: no traceback, exit 1."""

    _BINARY = b"%PDF-1.7\n\xff\xfe\x00\x80binary"
    _REFUSAL = "is not UTF-8 text; binary content is refused"

    def _assert_clean_refusal(
        self, result: Result, transport: RecordingTransport
    ) -> None:
        assert result.exit_code == 1, result.output
        assert self._REFUSAL in result.output
        assert "Traceback" not in result.output
        assert transport.requests == []

    def test_remember_refuses_binary_stdin(self, transport: RecordingTransport) -> None:
        result = runner.invoke(app, ["remember", "--name", "x"], input=self._BINARY)
        self._assert_clean_refusal(result, transport)

    def test_learn_refuses_binary_lesson(self, transport: RecordingTransport) -> None:
        lesson = self._BINARY.decode("utf-8", errors="surrogateescape")
        result = runner.invoke(app, ["learn", lesson])
        self._assert_clean_refusal(result, transport)
