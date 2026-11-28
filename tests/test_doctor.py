from __future__ import annotations

import builtins
import errno
import importlib
import io
import json
import logging
import os
import stat
import subprocess
import sys
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from typing import TYPE_CHECKING, Self
from unittest.mock import MagicMock, patch

import pytest

from quarry import (
    doctor,
    doctor_captures,
    doctor_daemon,
    doctor_inference,
    doctor_sync,
)
from quarry.claude_desktop_mcp import ClaudeDesktopMcp
from quarry.doctor import (
    _QUIETED_LOGGERS,
    _check_imports,
    _check_python_version,
    _quiet_logging,
    _run_checks,
    check_environment,
    run_install,
)
from quarry.doctor_captures import CaptureDiagnostics
from quarry.doctor_daemon import DaemonDiagnostics
from quarry.doctor_fts import FtsIndexCheck
from quarry.doctor_inference import InferenceDiagnostics
from quarry.doctor_mcp import ClaudeCodeMcp
from quarry.doctor_model import EmbeddingModel
from quarry.doctor_sync import SyncDiagnostics
from quarry.gpu_status import GpuStatus
from quarry.json_file import JsonFile
from quarry.prune_outcome import PruneKind, PruneOutcome
from quarry.results import CheckResult
from quarry.user_scope_shadow import UserScopeShadow
from tests.home_only import HomeOnly

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from types import ModuleType

MP = pytest.MonkeyPatch


class TestCheckPythonVersion:
    def test_always_passes(self):
        result = _check_python_version()
        assert result.passed is True
        assert result.required is False
        assert "." in result.message


class TestCheckEmbeddingModel:
    def test_both_files_cached(self, tmp_path: Path):
        model_path = tmp_path / "model_int8.onnx"
        tokenizer_path = tmp_path / "tokenizer.json"
        model_path.write_bytes(b"fake")
        tokenizer_path.write_bytes(b"fake")

        def _mock_cache(repo_id: str, filename: str, **kwargs: object) -> str:
            if "model_int8" in filename:
                return str(model_path)
            return str(tokenizer_path)

        with patch(
            "huggingface_hub.try_to_load_from_cache",
            side_effect=_mock_cache,
        ):
            result = EmbeddingModel.check()
        assert result.passed is True
        assert "ONNX" in result.message

    def test_model_not_cached(self):
        with patch(
            "huggingface_hub.try_to_load_from_cache",
            return_value=None,
        ):
            result = EmbeddingModel.check()
        assert result.passed is False
        assert "Not cached" in result.message

    def test_tokenizer_not_cached(self, tmp_path: Path):
        model_path = tmp_path / "model_int8.onnx"
        model_path.write_bytes(b"fake")

        def _mock_cache(repo_id: str, filename: str, **kwargs: object) -> str | None:
            if "model_int8" in filename:
                return str(model_path)
            return None

        with patch(
            "huggingface_hub.try_to_load_from_cache",
            side_effect=_mock_cache,
        ):
            result = EmbeddingModel.check()
        assert result.passed is False
        assert "Not cached" in result.message


class TestCheckImports:
    def test_checks_core_and_ocr_modules(self):
        result = _check_imports()
        # Verifies function runs without error; pass/fail depends on env
        assert result.name == "Core imports"
        assert "modules OK" in result.message or "Failed" in result.message

    def test_missing_import(self):
        import builtins

        real_import = builtins.__import__

        def mock_import(
            name: str,
            globals: dict[str, object] | None = None,
            locals: dict[str, object] | None = None,
            fromlist: tuple[str, ...] = (),
            level: int = 0,
        ) -> object:
            if name == "lancedb":
                raise ImportError("No module named 'lancedb'")
            return real_import(name, globals, locals, fromlist, level)

        with patch("builtins.__import__", side_effect=mock_import):
            result = _check_imports()
        assert result.passed is False
        assert "lancedb" in result.message


class TestCheckImportsExcludesCv2:
    def test_cv2_import_failure_does_not_fail_core_imports(self):
        # cv2 is rapidocr's transitive GUI-linked dep, not a quarry core import;
        # a headless box where it won't load must still pass Core imports.
        import builtins

        real_import = builtins.__import__

        def mock_import(
            name: str,
            globals: dict[str, object] | None = None,
            locals: dict[str, object] | None = None,
            fromlist: tuple[str, ...] = (),
            level: int = 0,
        ) -> object:
            if name == "cv2":
                msg = "libGL.so.1: cannot open shared object file"
                raise ImportError(msg)
            return real_import(name, globals, locals, fromlist, level)

        with patch("builtins.__import__", side_effect=mock_import):
            result = _check_imports()
        assert result.passed is True
        assert "cv2" not in result.message


class TestCheckClaudeCodeMcp:
    """Tests for the file-based Claude Code MCP check.

    The check reads ``~/.claude/plugins/installed_plugins.json`` directly
    instead of shelling out to ``claude mcp list``.
    """

    @staticmethod
    def _write_plugins(
        tmp_path: Path,
        plugins: dict[str, object],
        *,
        version: int = 2,
    ) -> Path:
        """Write an installed_plugins.json under *tmp_path* and return its path."""
        plugins_path = tmp_path / ".claude" / "plugins" / "installed_plugins.json"
        plugins_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": version, "plugins": plugins}
        plugins_path.write_text(json.dumps(payload), encoding="utf-8")
        return plugins_path

    @staticmethod
    def _make_plugin_dir(install_path: Path) -> None:
        """Create a minimal ``.claude-plugin/plugin.json`` with an mcpServers entry."""
        plugin_json = install_path / ".claude-plugin" / "plugin.json"
        plugin_json.parent.mkdir(parents=True, exist_ok=True)
        manifest = {
            "name": "quarry",
            "mcpServers": {
                "quarry": {"type": "stdio", "command": "quarry", "args": ["mcp"]},
            },
        }
        plugin_json.write_text(json.dumps(manifest), encoding="utf-8")

    def test_quarry_configured(self, tmp_path: Path):
        install_path = tmp_path / "plugins" / "cache" / "punt-labs" / "quarry" / "1.0.0"
        self._make_plugin_dir(install_path)
        plugins_path = self._write_plugins(
            tmp_path,
            {
                "quarry@punt-labs": [
                    {"scope": "user", "installPath": str(install_path)}
                ],
            },
        )
        result = ClaudeCodeMcp(plugins_path).check()
        assert result.passed is True
        assert "configured" in result.message

    def test_quarry_not_configured(self, tmp_path: Path):
        plugins_path = self._write_plugins(
            tmp_path,
            {
                "other@example": [{"scope": "user", "installPath": "/fake"}],
            },
        )
        result = ClaudeCodeMcp(plugins_path).check()
        assert result.passed is False
        assert "not configured" in result.message

    def test_no_plugin_registry(self, tmp_path: Path):
        missing = tmp_path / "nonexistent" / "installed_plugins.json"
        result = ClaudeCodeMcp(missing).check()
        assert result.passed is False
        assert result.required is False
        assert "no plugin registry" in result.message

    def test_invalid_json(self, tmp_path: Path):
        plugins_path = tmp_path / ".claude" / "plugins" / "installed_plugins.json"
        plugins_path.parent.mkdir(parents=True, exist_ok=True)
        plugins_path.write_text("{invalid json", encoding="utf-8")
        result = ClaudeCodeMcp(plugins_path).check()
        assert result.passed is False
        assert "config error" in result.message

    def test_install_path_missing(self, tmp_path: Path):
        """Registry lists quarry but the installPath directory doesn't exist."""
        plugins_path = self._write_plugins(
            tmp_path,
            {
                "quarry@punt-labs": [
                    {"scope": "user", "installPath": "/nonexistent/path"}
                ],
            },
        )
        result = ClaudeCodeMcp(plugins_path).check()
        assert result.passed is False
        assert "plugin files missing" in result.message

    def test_empty_entries_list(self, tmp_path: Path):
        """Registry has the key but an empty list of entries."""
        plugins_path = self._write_plugins(tmp_path, {"quarry@punt-labs": []})
        result = ClaudeCodeMcp(plugins_path).check()
        assert result.passed is False
        assert "not configured" in result.message

    def test_unexpected_schema_list_returns_error(self, tmp_path: Path):
        """Registry with unexpected shape (list not dict) degrades."""
        plugins_path = tmp_path / ".claude" / "plugins" / "installed_plugins.json"
        plugins_path.parent.mkdir(parents=True, exist_ok=True)
        plugins_path.write_text("[]", encoding="utf-8")
        result = ClaudeCodeMcp(plugins_path).check()
        assert not result.passed
        assert result.required is False
        assert "config error" in result.message

    def test_unexpected_schema_plugins_not_list(self, tmp_path: Path):
        """Plugin entry is a string instead of list of dicts."""
        plugins_path = self._write_plugins(
            tmp_path,
            {"quarry@punt-labs": "not-a-list"},
        )
        result = ClaudeCodeMcp(plugins_path).check()
        assert not result.passed
        assert result.required is False
        assert "config error" in result.message

    def test_empty_install_path_returns_error(self, tmp_path: Path):
        """Entry with empty installPath is caught before Path('') becomes '.'."""
        plugins_path = self._write_plugins(
            tmp_path,
            {"quarry@punt-labs": [{"scope": "user", "installPath": ""}]},
        )
        result = ClaudeCodeMcp(plugins_path).check()
        assert not result.passed
        assert result.required is False
        assert "empty installPath" in result.message

    def test_missing_install_path_key_returns_error(self, tmp_path: Path):
        """Entry with no installPath key at all is caught."""
        plugins_path = self._write_plugins(
            tmp_path,
            {"quarry@punt-labs": [{"scope": "user"}]},
        )
        result = ClaudeCodeMcp(plugins_path).check()
        assert not result.passed
        assert result.required is False
        assert "empty installPath" in result.message

    def test_project_scope_only_does_not_satisfy_the_check(self, tmp_path: Path):
        """A plugin installed only for one project does not own the server globally.

        The registry entry carries ``projectPath`` and no ``scope: user``
        sibling -- this must not be mistaken for a global install, or
        :meth:`ClaudeCodeMcp.configure` skips the user-scope add and
        :class:`~quarry.doctor_mcp.UserScopeShadow` deletes the fallback
        entry a non-plugin user still needs.
        """
        install_path = tmp_path / "plugins" / "cache" / "punt-labs" / "quarry" / "1.0.0"
        self._make_plugin_dir(install_path)
        plugins_path = self._write_plugins(
            tmp_path,
            {
                "quarry@punt-labs": [
                    {
                        "scope": "project",
                        "projectPath": "/some/other/project",
                        "installPath": str(install_path),
                    }
                ],
            },
        )
        result = ClaudeCodeMcp(plugins_path).check()
        assert result.passed is False
        assert "not configured" in result.message

    def test_user_scope_entry_among_project_entries_satisfies_the_check(
        self, tmp_path: Path
    ):
        """A user-scope entry makes the plugin global even alongside project ones."""
        install_path = tmp_path / "plugins" / "cache" / "punt-labs" / "quarry" / "1.0.0"
        self._make_plugin_dir(install_path)
        plugins_path = self._write_plugins(
            tmp_path,
            {
                "quarry@punt-labs": [
                    {
                        "scope": "project",
                        "projectPath": "/some/other/project",
                        "installPath": "/irrelevant",
                    },
                    {"scope": "user", "installPath": str(install_path)},
                ],
            },
        )
        result = ClaudeCodeMcp(plugins_path).check()
        assert result.passed is True
        assert "configured" in result.message

    def test_manifest_missing_mcp_server(self, tmp_path: Path):
        """plugin.json exists but has no quarry MCP server entry."""
        install_path = tmp_path / "plugins" / "cache" / "punt-labs" / "quarry" / "1.0.0"
        plugin_json = install_path / ".claude-plugin" / "plugin.json"
        plugin_json.parent.mkdir(parents=True, exist_ok=True)
        manifest = {"name": "quarry", "mcpServers": {}}
        plugin_json.write_text(json.dumps(manifest), encoding="utf-8")
        plugins_path = self._write_plugins(
            tmp_path,
            {
                "quarry@punt-labs": [
                    {"scope": "user", "installPath": str(install_path)}
                ],
            },
        )
        result = ClaudeCodeMcp(plugins_path).check()
        assert result.passed is False
        assert "manifest missing" in result.message


class TestCheckClaudeDesktopMcp:
    def test_desktop_not_installed(self, tmp_path: Path):
        result = ClaudeDesktopMcp(tmp_path / "nonexistent" / "config.json").check()
        assert result.passed is False
        assert "not installed" in result.message

    def test_quarry_configured(self, tmp_path: Path):
        config_path = tmp_path / "claude_desktop_config.json"
        config = {"mcpServers": {"quarry": {"command": "uvx", "args": []}}}
        config_path.write_text(json.dumps(config))
        result = ClaudeDesktopMcp(config_path).check()
        assert result.passed is True
        assert "configured" in result.message

    def test_quarry_not_configured(self, tmp_path: Path):
        config_path = tmp_path / "claude_desktop_config.json"
        config = {"mcpServers": {"other": {"command": "npx", "args": []}}}
        config_path.write_text(json.dumps(config))
        result = ClaudeDesktopMcp(config_path).check()
        assert result.passed is False
        assert "not configured" in result.message

    def test_no_config_file(self, tmp_path: Path):
        config_path = tmp_path / "claude_desktop_config.json"
        result = ClaudeDesktopMcp(config_path).check()
        assert result.passed is False
        assert "no config file" in result.message


class TestHumanSize:
    def test_bytes(self):
        assert "500" in EmbeddingModel.human_size(500)
        assert "B" in EmbeddingModel.human_size(500)

    def test_kilobytes(self):
        result = EmbeddingModel.human_size(2048)
        assert "KB" in result

    def test_megabytes(self):
        result = EmbeddingModel.human_size(5 * 1024 * 1024)
        assert "MB" in result

    def test_gigabytes(self):
        result = EmbeddingModel.human_size(2 * 1024 * 1024 * 1024)
        assert "GB" in result


class TestQuietLogging:
    def test_suppresses_third_party_logging_and_restores_it(self):
        third_party = logging.getLogger("RapidOCR")
        before = third_party.level
        with _quiet_logging():
            assert third_party.level == logging.CRITICAL
        assert third_party.level == before

    def test_leaves_quarrys_own_errors_reaching_the_handlers(self, caplog):
        with caplog.at_level(logging.ERROR), _quiet_logging():
            logging.getLogger("quarry.doctor_stop_timeout").error("check failed")
            logging.getLogger("RapidOCR").error("noisy third party")

        assert "check failed" in caplog.text
        assert "noisy third party" not in caplog.text

    def test_does_not_touch_the_root_logger(self):
        root = logging.getLogger()
        before = root.level
        with _quiet_logging():
            assert root.level == before

    @pytest.mark.parametrize(
        ("module", "name"),
        [
            ("rapidocr.utils.log", "RapidOCR"),
            ("huggingface_hub.file_download", "huggingface_hub"),
            ("urllib3.connectionpool", "urllib3"),
            ("httpx", "httpx"),
            ("PIL.Image", "PIL"),
        ],
    )
    def test_every_quieted_name_is_one_its_library_creates(self, module, name):
        importlib.import_module(module)

        created = set(logging.root.manager.loggerDict)

        assert name in _QUIETED_LOGGERS
        assert name in created or any(c.startswith(f"{name}.") for c in created)

    def test_nothing_quieted_is_a_name_no_library_creates(self):
        assert set(_QUIETED_LOGGERS) == {
            "RapidOCR",
            "huggingface_hub",
            "urllib3",
            "httpx",
            "PIL",
        }

    def test_the_ocr_engines_own_logger_stays_silent_during_the_checks(self):
        engine = importlib.import_module("rapidocr.utils.log").logger
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        engine.addHandler(handler)
        try:
            engine.info("heard")  # the control: the logger does speak
            with _quiet_logging():
                engine.info("init noise")
                engine.error("init noise")
        finally:
            engine.removeHandler(handler)

        assert "heard" in stream.getvalue()
        assert "init noise" not in stream.getvalue()


class TestNoExpensiveChecks:
    """Doctor is a fast environment check; no module of it may walk or load.

    Structural rather than timed: a wall-clock budget would measure the machine
    the suite happens to run on.  What is actually being defended is that the two
    operations that made doctor cost tens of seconds — a ``du`` walk of the whole
    data tree, and instantiating the OCR engine to prove it works — do not come
    back under their current names (``dir_size_bytes``, ``OcrEngine``); a
    reimplementation under new names would need a fresh review to slip past.

    Every module doctor draws checks from is scanned, not just ``doctor.py``: a
    future expensive check is as likely to be added beside the sync or capture
    diagnostics as beside the ones that already live in the entry module.
    """

    @staticmethod
    def _doctor_sources() -> dict[str, str]:
        """Return the source of every module ``check_environment`` draws from."""
        modules = (
            doctor,
            doctor_captures,
            doctor_daemon,
            doctor_inference,
            doctor_sync,
        )
        return {m.__name__: Path(m.__file__ or "").read_text() for m in modules}

    def test_the_data_tree_is_never_walked(self) -> None:
        """No check may size the data directory; that walk cost 9-14 seconds."""
        for name, source in self._doctor_sources().items():
            assert "dir_size_bytes" not in source, name

    def test_no_ocr_engine_is_built(self) -> None:
        """Loading RapidOCR's models to report availability cost 1.8 seconds."""
        assert not hasattr(InferenceDiagnostics, "local_ocr")
        for name, source in self._doctor_sources().items():
            assert "OcrEngine" not in source, name


class TestCheckEnvironment:
    def test_returns_zero_when_all_pass(self, tmp_path: Path, monkeypatch: MP):
        data_dir = tmp_path / ".punt-labs" / "quarry" / "data" / "default" / "lancedb"
        data_dir.mkdir(parents=True)
        HomeOnly.apply(monkeypatch, tmp_path)
        import quarry.doctor as doctor_mod

        _ok = CheckResult
        monkeypatch.setattr(
            doctor_mod,
            "_check_imports",
            lambda: _ok(name="Core imports", passed=True, message="mocked"),
        )
        monkeypatch.setattr(
            EmbeddingModel,
            "check",
            staticmethod(
                lambda: _ok(name="Embedding model", passed=True, message="mocked")
            ),
        )
        monkeypatch.setattr(
            InferenceDiagnostics,
            "onnx_provider",
            lambda: _ok(
                name="ONNX provider", passed=True, message="mocked", required=False
            ),
        )
        monkeypatch.setattr(
            ClaudeCodeMcp,
            "check",
            lambda _self: _ok(name="Claude Code MCP", passed=True, message="mocked"),
        )
        monkeypatch.setattr(
            ClaudeDesktopMcp,
            "check",
            lambda _self: _ok(name="Claude Desktop MCP", passed=True, message="mocked"),
        )
        monkeypatch.setattr(
            FtsIndexCheck,
            "check",
            lambda _p: _ok(
                name="FTS index", passed=True, message="mocked", required=False
            ),
        )
        monkeypatch.setattr(
            SyncDiagnostics,
            "directories",
            lambda _p: _ok(
                name="Sync directories",
                passed=True,
                message="mocked",
                required=False,
            ),
        )
        assert check_environment() == 0

    def test_returns_one_when_required_fails(self, tmp_path: Path, monkeypatch: MP):
        HomeOnly.apply(monkeypatch, tmp_path)
        monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
        monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
        monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")
        # Stub the advisory ONNX/OCR probes: both build a real RapidOCR/ONNX
        # engine (model load or download) that can exceed the test timeout under
        # full-suite load. They are required=False, so they never affect this
        # return code — the point here is that the required data_directory check
        # fails (home is an empty tmp_path) and drives the exit code to 1.
        _ok = CheckResult
        monkeypatch.setattr(
            InferenceDiagnostics,
            "onnx_provider",
            lambda: _ok(
                name="ONNX provider", passed=True, message="mocked", required=False
            ),
        )
        assert check_environment() == 1


class TestPruneUserScopeShadowCheck:
    """The doctor-side wiring of the opportunistic strip."""

    def test_a_removal_passes_and_names_it(self):
        result = PruneOutcome(removed=("user scope",)).as_check_result()
        assert result.passed is True
        assert result.required is False
        assert "removed" in result.message

    def test_passes_when_nothing_to_prune(self):
        result = PruneOutcome().as_check_result()
        assert result.passed is True
        assert "nothing to prune" in result.message

    def test_warns_when_the_file_could_not_be_checked(self):
        """An unreadable ``~/.claude.json`` is a warning, never mistaken for clean."""
        result = PruneOutcome(detail="larger than 999 bytes").as_check_result()
        assert result.passed is False
        assert result.required is False
        assert "could not check" in result.message
        assert "larger than 999 bytes" in result.message
        assert "nothing to prune" not in result.message

    def test_is_wired_into_run_checks(self, tmp_path: Path, monkeypatch: MP):
        """The check entry is present in the full `quarry doctor` report."""
        HomeOnly.apply(monkeypatch, tmp_path)
        absent = PruneOutcome()
        monkeypatch.setattr(UserScopeShadow, "prune", lambda _self: absent)
        names = [check.name for check in _run_checks()]
        assert "Stray quarry MCP entries" in names


_INSERT_DIR = (
    "INSERT INTO directories (directory, collection, registered_at) VALUES (?, ?, ?)"
)
_INSERT_FILE = (
    "INSERT INTO files"
    " (path, collection, document_name, mtime, size, ingested_at)"
    " VALUES (?, ?, ?, ?, ?, ?)"
)


class TestCheckFtsHealth:
    """Tests for the FTS index health check."""

    def test_no_database(self, tmp_path: Path) -> None:
        db_path = tmp_path / "nonexistent" / "lancedb"
        result = FtsIndexCheck.check(db_path)
        assert result.passed is True
        assert result.required is False
        assert "no database yet" in result.message

    def test_no_table(self, tmp_path: Path) -> None:
        from quarry.db.storage import get_db

        db_path = tmp_path / "lancedb"
        get_db(db_path)  # creates empty db
        result = FtsIndexCheck.check(db_path)
        assert result.passed is True
        assert "no table yet" in result.message

    def test_healthy_fts(self, tmp_path: Path) -> None:
        """FTS query succeeds — check reports healthy."""
        from unittest.mock import MagicMock

        from quarry.db.facade import Database

        db_path = tmp_path / "lancedb"
        db_path.mkdir(parents=True)

        mock_query = MagicMock()
        mock_query.limit.return_value = mock_query
        mock_query.to_list.return_value = []

        mock_table = MagicMock()
        mock_table.search.return_value = mock_query

        mock_db = MagicMock()
        mock_db.list_tables.return_value = MagicMock(tables=["chunks"])
        mock_db.open_table.return_value = mock_table

        with patch.object(Database, "connect", return_value=Database(mock_db)):
            result = FtsIndexCheck.check(db_path)
        assert result.passed is True
        assert result.message == "healthy"
        assert result.required is False

    def test_stale_fts_runtime_error(self, tmp_path: Path) -> None:
        """RuntimeError from FTS query means stale index."""
        from unittest.mock import MagicMock

        from quarry.db.facade import Database

        db_path = tmp_path / "lancedb"
        db_path.mkdir(parents=True)

        mock_query = MagicMock()
        mock_query.limit.return_value = mock_query
        mock_query.to_list.side_effect = RuntimeError("stale fragment")

        mock_table = MagicMock()
        mock_table.search.return_value = mock_query

        mock_db = MagicMock()
        mock_db.list_tables.return_value = MagicMock(tables=["chunks"])
        mock_db.open_table.return_value = mock_table

        with patch.object(Database, "connect", return_value=Database(mock_db)):
            result = FtsIndexCheck.check(db_path)
        assert result.passed is False
        assert "stale" in result.message
        assert result.required is False

    def test_missing_fts_os_error(self, tmp_path: Path) -> None:
        """OSError from FTS query means missing index."""
        from unittest.mock import MagicMock

        from quarry.db.facade import Database

        db_path = tmp_path / "lancedb"
        db_path.mkdir(parents=True)

        mock_query = MagicMock()
        mock_query.limit.return_value = mock_query
        mock_query.to_list.side_effect = OSError("index missing")

        mock_table = MagicMock()
        mock_table.search.return_value = mock_query

        mock_db = MagicMock()
        mock_db.list_tables.return_value = MagicMock(tables=["chunks"])
        mock_db.open_table.return_value = mock_table

        with patch.object(Database, "connect", return_value=Database(mock_db)):
            result = FtsIndexCheck.check(db_path)
        assert result.passed is False
        assert "missing" in result.message
        assert result.required is False


class TestCheckSyncDirectories:
    """Tests for the sync directory existence check."""

    def test_no_registry_file(self, tmp_path: Path) -> None:
        registry_path = tmp_path / "nonexistent" / "registry.db"
        result = SyncDiagnostics.directories(registry_path)
        assert result.passed is True
        assert result.required is False
        assert "no registrations" in result.message

    def test_all_directories_exist(self, tmp_path: Path) -> None:
        from datetime import UTC, datetime

        from quarry.sync_registry import SyncRegistry

        registry_path = tmp_path / "registry.db"
        conn = SyncRegistry(registry_path)
        sync_dir = tmp_path / "docs"
        sync_dir.mkdir()
        now = datetime.now(UTC).isoformat()
        conn.execute(
            _INSERT_DIR,
            (str(sync_dir), "good-col", now),
        )
        conn.commit()
        conn.close()

        result = SyncDiagnostics.directories(registry_path)
        assert result.passed is True
        assert "1 directories OK" in result.message
        assert result.required is False

    def test_file_at_path_not_treated_as_directory(self, tmp_path: Path) -> None:
        """A regular file at the registered path is not a valid sync directory."""
        from datetime import UTC, datetime

        from quarry.sync_registry import SyncRegistry

        registry_path = tmp_path / "registry.db"
        conn = SyncRegistry(registry_path)
        fake_file = tmp_path / "not-a-dir"
        fake_file.write_text("I am a file")
        now = datetime.now(UTC).isoformat()
        conn.execute(
            _INSERT_DIR,
            (str(fake_file), "file-col", now),
        )
        conn.commit()
        conn.close()

        result = SyncDiagnostics.directories(registry_path)
        assert result.passed is False
        assert "1 missing" in result.message
        assert "file-col" in result.message
        assert result.required is False

    def test_missing_directory(self, tmp_path: Path) -> None:
        from datetime import UTC, datetime

        from quarry.sync_registry import SyncRegistry

        registry_path = tmp_path / "registry.db"
        conn = SyncRegistry(registry_path)
        now = datetime.now(UTC).isoformat()
        # Register a directory that doesn't exist
        conn.execute(
            _INSERT_DIR,
            (str(tmp_path / "deleted"), "gone-col", now),
        )
        conn.commit()
        conn.close()

        result = SyncDiagnostics.directories(registry_path)
        assert result.passed is False
        assert "1 missing" in result.message
        assert "gone-col" in result.message
        assert result.required is False

    def test_no_registrations(self, tmp_path: Path) -> None:
        from quarry.sync_registry import SyncRegistry

        registry_path = tmp_path / "registry.db"
        conn = SyncRegistry(registry_path)
        conn.close()

        result = SyncDiagnostics.directories(registry_path)
        assert result.passed is True
        assert "no registrations" in result.message


def _mock_install_deps(monkeypatch: MP) -> None:
    """Stub out MCP config, service registration, check_environment.

    Also stubs the headless-OpenCV step: a real ``enforce`` runs a
    ``pip install --force-reinstall`` subprocess, which is slow and mutates the
    test environment — a unit test must not reinstall packages.
    """
    import quarry.doctor as doctor_mod

    def noop(_self: object) -> CheckResult:
        return CheckResult(name="stub", passed=True, message="mocked")

    monkeypatch.setattr(ClaudeCodeMcp, "configure", noop)
    monkeypatch.setattr(ClaudeDesktopMcp, "configure", noop)
    monkeypatch.setattr(doctor_mod, "check_environment", lambda **_kw: 0)
    monkeypatch.setattr("quarry.service._systemd_install", lambda: None)
    monkeypatch.setattr("quarry.service._launchd_install", lambda: None)
    monkeypatch.setattr(
        "quarry.opencv_headless.HeadlessOpenCv.enforce",
        lambda _self: "opencv-python-headless (mocked)",
    )
    # GpuRuntime.ensure() shells out to `uv pip install onnxruntime-gpu` on a
    # CUDA host, which mutates the running venv (removing onnxruntime and
    # cascading ModuleNotFoundError into every later test in the session).
    # Default to NO_GPU; individual tests may still patch ensure() to a
    # specific GpuStatus for the failure-path scenarios.
    monkeypatch.setattr(
        "quarry.gpu_runtime.GpuRuntime.ensure",
        classmethod(lambda cls: GpuStatus.NO_GPU),
    )


class _ScriptedClaude:
    """A mock ``claude`` binary: record each argv, return scripted results.

    Class-5 pattern — hand it a list of ``(returncode, stderr)`` in call order;
    it records every ``subprocess.run`` argv so a test can assert the add/remove
    sequence the add-first replace performs.
    """

    __slots__ = ("_calls", "_results")

    _results: list[tuple[int, str]]
    _calls: list[list[str]]

    def __new__(cls, results: list[tuple[int, str]]) -> Self:
        self = super().__new__(cls)
        self._results = results
        self._calls = []
        return self

    def run(self, argv: list[str], **_kw: object) -> object:
        self._calls.append(argv)
        code, stderr = self._results[len(self._calls) - 1]
        return type("CP", (), {"returncode": code, "stdout": "", "stderr": stderr})()

    @property
    def verbs(self) -> list[list[str]]:
        """Return the (verb, server-name) pair of each recorded call."""
        return [c[2:4] for c in self._calls]

    @property
    def calls(self) -> list[list[str]]:
        return self._calls


class TestConfigureClaudeCode:
    @staticmethod
    def _install(monkeypatch: MP, results: list[tuple[int, str]]) -> _ScriptedClaude:
        monkeypatch.setattr(
            "quarry.claude_mcp_registration.shutil.which",
            lambda _name: "/usr/bin/claude",
        )
        claude = _ScriptedClaude(results)
        monkeypatch.setattr("quarry.claude_call.subprocess.run", claude.run)
        return claude

    def test_claude_not_on_path(self, monkeypatch: MP):
        monkeypatch.setattr(
            "quarry.claude_mcp_registration.shutil.which", lambda _name: None
        )
        result = ClaudeCodeMcp().configure()
        assert result.passed is False
        assert "not found" in result.message

    def test_fresh_add_succeeds_without_remove(self, monkeypatch: MP):
        """A fresh slot: the add succeeds outright, no remove is ever issued."""
        claude = self._install(monkeypatch, [(0, "")])
        result = ClaudeCodeMcp().configure()
        assert result.passed is True
        assert "configured" in result.message
        assert ["remove", "quarry"] not in claude.verbs

    def test_fresh_add_uses_user_scope(self, monkeypatch: MP):
        """The add registers at ``--scope user``, not the ``local`` default.

        Quarry install is a once-per-machine operation; a ``local``-scope
        entry is pinned to whatever cwd install happened to run from.
        """
        claude = self._install(monkeypatch, [(0, "")])
        result = ClaudeCodeMcp().configure()
        assert result.passed is True
        assert "scope: user" in result.message
        add_argv = claude.calls[-1]
        assert "--scope" in add_argv
        assert add_argv[add_argv.index("--scope") + 1] == "user"

    def test_replaces_stale_entry(self, monkeypatch: MP):
        """A stale ``quarry`` entry blocks the add → remove → re-add wins (djb).

        The add is tried first; only its "already exists" failure triggers the
        remove, then the direct ``quarry mcp`` is re-added.
        """
        claude = self._install(monkeypatch, [(1, "already exists"), (0, ""), (0, "")])
        result = ClaudeCodeMcp().configure()

        assert result.passed is True
        assert claude.verbs == [
            ["add", "quarry"],
            ["remove", "quarry"],
            ["add", "quarry"],
        ]
        # The remove targets --scope user too: an unscoped remove is ambiguous
        # when a stale local-scope entry and the user-scope entry coexist, and
        # may not clear the blocker.
        remove_argv = claude.calls[1]
        assert remove_argv[1:] == ["mcp", "remove", "quarry", "--scope", "user"]
        # The successful re-add registers the direct `quarry mcp`, not a proxy.
        add_argv = claude.calls[-1]
        assert add_argv[-2:] == ["quarry", "mcp"]
        assert "mcp-proxy" not in " ".join(add_argv)

    def test_remove_itself_fails_hints_local_scope(self, monkeypatch: MP):
        """When the remove itself fails, the message hints at the known cause.

        A stale ``local``-scope entry can shadow the ``user``-scope one and
        cause exactly this kind of remove failure (documented in the
        CHANGELOG). The failure message must name the remediation command
        directly, not just point at ``claude mcp list``.
        """
        claude = self._install(monkeypatch, [(1, "already exists"), (1, "denied")])
        result = ClaudeCodeMcp().configure()

        assert result.passed is False
        assert ["remove", "quarry"] in claude.verbs
        assert "could not be removed" in result.message
        assert "denied" in result.message
        assert "claude mcp remove quarry --scope local" in result.message

    def test_removed_then_readd_fails_is_surfaced(self, monkeypatch: MP):
        """remove-succeeds + re-add-fails is NOT reported as configured (djb).

        The user is told the entry was removed and the re-add failed, so they
        know to re-run — never a silent wipe reported as success.
        """
        claude = self._install(
            monkeypatch, [(1, "already exists"), (0, ""), (1, "boom")]
        )
        result = ClaudeCodeMcp().configure()

        assert result.passed is False
        assert ["remove", "quarry"] in claude.verbs
        assert "removed" in result.message
        assert "re-add failed" in result.message
        assert "boom" in result.message
        # The remediation command must itself use --scope user -- telling the
        # user to run the scope-less form would reintroduce this bug.
        assert "claude mcp add quarry --scope user -- quarry mcp" in result.message

    def test_fresh_add_fails_leaves_no_remove(self, monkeypatch: MP):
        """A non-"already exists" add failure surfaces and never removes."""
        claude = self._install(monkeypatch, [(1, "permission denied")])
        result = ClaudeCodeMcp().configure()
        assert result.passed is False
        assert "permission denied" in result.message
        assert ["remove", "quarry"] not in claude.verbs


class TestConfigurePluginScopeGate:
    """``configure()`` must not shadow a plugin-declared MCP server.

    The quarry Claude Code plugin's own ``plugin.json`` already declares
    ``mcpServers.quarry``; a user-scope ``claude mcp add`` on top of that
    shadows the plugin's entry (tool-enable-disable.md §2.6/§2.8). When the
    plugin registry already proves quarry configured, ``configure()`` must be
    a no-op: no ``claude mcp add`` call, a passing result.
    """

    @staticmethod
    def _write_plugins(tmp_path: Path, plugins: dict[str, object]) -> Path:
        plugins_path = tmp_path / ".claude" / "plugins" / "installed_plugins.json"
        plugins_path.parent.mkdir(parents=True, exist_ok=True)
        plugins_path.write_text(
            json.dumps({"version": 2, "plugins": plugins}), encoding="utf-8"
        )
        return plugins_path

    @staticmethod
    def _make_plugin_dir(install_path: Path) -> None:
        plugin_json = install_path / ".claude-plugin" / "plugin.json"
        plugin_json.parent.mkdir(parents=True, exist_ok=True)
        manifest = {
            "name": "quarry",
            "mcpServers": {
                "quarry": {"type": "stdio", "command": "quarry", "args": ["mcp"]},
            },
        }
        plugin_json.write_text(json.dumps(manifest), encoding="utf-8")

    def test_plugin_present_configure_is_a_no_op(self, tmp_path: Path, monkeypatch: MP):
        """Plugin registered -> no ``claude mcp add`` call, a passing no-op."""
        install_path = tmp_path / "plugins" / "cache" / "punt-labs" / "quarry" / "1.0.0"
        self._make_plugin_dir(install_path)
        plugins_path = self._write_plugins(
            tmp_path,
            {"quarry@punt-labs": [{"scope": "user", "installPath": str(install_path)}]},
        )
        claude = _ScriptedClaude([])
        monkeypatch.setattr(
            "quarry.claude_mcp_registration.shutil.which",
            lambda _name: "/usr/bin/claude",
        )
        monkeypatch.setattr("quarry.claude_call.subprocess.run", claude.run)

        result = ClaudeCodeMcp(plugins_path).configure()

        assert result.passed is True
        assert "via plugin" in result.message
        assert claude.calls == []

    def test_no_plugin_configure_still_runs_the_user_scope_add(
        self, tmp_path: Path, monkeypatch: MP
    ):
        """No plugin in the registry -> the ``--no-plugin`` path still adds."""
        missing_registry = tmp_path / "nonexistent" / "installed_plugins.json"
        claude = _ScriptedClaude([(0, "")])
        monkeypatch.setattr(
            "quarry.claude_mcp_registration.shutil.which",
            lambda _name: "/usr/bin/claude",
        )
        monkeypatch.setattr("quarry.claude_call.subprocess.run", claude.run)

        result = ClaudeCodeMcp(missing_registry).configure()

        assert result.passed is True
        assert "scope: user" in result.message
        assert claude.verbs == [["add", "quarry"]]


class TestUserScopeShadow:
    """Opportunistically strip a stray ``~/.claude.json`` entry.

    The strip is scoped to when the plugin is confirmed registered (the entry
    is genuinely shadow only then); absent plugin, absent file, or an absent
    key are all no-ops that never touch the file.
    """

    @pytest.fixture(autouse=True)
    def _home(self, tmp_path: Path, monkeypatch: MP) -> None:
        """Make ``tmp_path`` the home, so ``~/.claude.json`` lands inside it."""
        HomeOnly.apply(monkeypatch, tmp_path)

    @staticmethod
    def _write_plugins(tmp_path: Path, plugins: dict[str, object]) -> Path:
        plugins_path = tmp_path / ".claude" / "plugins" / "installed_plugins.json"
        plugins_path.parent.mkdir(parents=True, exist_ok=True)
        plugins_path.write_text(
            json.dumps({"version": 2, "plugins": plugins}), encoding="utf-8"
        )
        return plugins_path

    @staticmethod
    def _make_plugin_dir(install_path: Path) -> None:
        plugin_json = install_path / ".claude-plugin" / "plugin.json"
        plugin_json.parent.mkdir(parents=True, exist_ok=True)
        manifest = {
            "name": "quarry",
            "mcpServers": {
                "quarry": {"type": "stdio", "command": "quarry", "args": ["mcp"]},
            },
        }
        plugin_json.write_text(json.dumps(manifest), encoding="utf-8")

    def _configured_plugin(self, tmp_path: Path) -> ClaudeCodeMcp:
        """Return a ``ClaudeCodeMcp`` whose ``check()`` passes (plugin registered)."""
        install_path = tmp_path / "plugins" / "cache" / "punt-labs" / "quarry" / "1.0.0"
        self._make_plugin_dir(install_path)
        plugins_path = self._write_plugins(
            tmp_path,
            {"quarry@punt-labs": [{"scope": "user", "installPath": str(install_path)}]},
        )
        return ClaudeCodeMcp(plugins_path)

    def test_plugin_present_and_entry_present_removes_exactly_that_key(
        self, tmp_path: Path
    ):
        """The quarry key is removed; every other ``mcpServers`` entry survives."""
        claude_json = tmp_path / ".claude.json"
        claude_json.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "quarry": {"command": "quarry", "args": ["mcp"]},
                        "other": {"command": "other-tool"},
                    }
                }
            ),
            encoding="utf-8",
        )
        plugin = self._configured_plugin(tmp_path)

        result = UserScopeShadow(plugin).prune()

        assert result.kind is PruneKind.REMOVED
        config = json.loads(claude_json.read_text())
        assert "quarry" not in config["mcpServers"]
        assert config["mcpServers"]["other"] == {"command": "other-tool"}

    def test_an_absolute_path_quarry_command_still_matches(self, tmp_path: Path):
        """quarry writes `command: quarry`, but a resolved absolute path is ours too."""
        claude_json = tmp_path / ".claude.json"
        claude_json.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "quarry": {"command": "/usr/local/bin/quarry", "args": ["mcp"]}
                    }
                }
            ),
            encoding="utf-8",
        )
        plugin = self._configured_plugin(tmp_path)

        result = UserScopeShadow(plugin).prune()

        assert result.kind is PruneKind.REMOVED
        assert "quarry" not in json.loads(claude_json.read_text())["mcpServers"]

    def test_a_custom_quarry_entry_is_preserved_not_deleted(self, tmp_path: Path):
        """A user-set custom `quarry` command/remote is NOT the shadow -> keep it.

        The strip removes only the `quarry mcp` registration quarry itself
        writes; deleting a deliberately customized entry would be silent data
        loss.
        """
        claude_json = tmp_path / ".claude.json"
        custom = {"command": "my-quarry-proxy", "args": ["--serve", "mcp"]}
        claude_json.write_text(
            json.dumps({"mcpServers": {"quarry": custom}}), encoding="utf-8"
        )
        plugin = self._configured_plugin(tmp_path)

        result = UserScopeShadow(plugin).prune()

        assert result.kind is PruneKind.PRESERVED
        assert json.loads(claude_json.read_text())["mcpServers"]["quarry"] == custom

    def test_key_absent_is_a_no_op_and_never_writes(self, tmp_path: Path):
        """No ``quarry`` key -> no write, confirmed by an unchanged mtime."""
        claude_json = tmp_path / ".claude.json"
        original = json.dumps({"mcpServers": {"other": {"command": "other-tool"}}})
        claude_json.write_text(original, encoding="utf-8")
        before = claude_json.stat().st_mtime_ns
        plugin = self._configured_plugin(tmp_path)

        result = UserScopeShadow(plugin).prune()

        assert result.kind is PruneKind.ABSENT
        assert claude_json.stat().st_mtime_ns == before
        assert claude_json.read_text() == original

    def test_plugin_absent_is_a_no_op_even_with_the_key_present(self, tmp_path: Path):
        """No plugin in the registry -> never strip (the --no-plugin path needs it)."""
        claude_json = tmp_path / ".claude.json"
        original = json.dumps(
            {"mcpServers": {"quarry": {"command": "quarry", "args": ["mcp"]}}}
        )
        claude_json.write_text(original, encoding="utf-8")
        missing_registry = tmp_path / "nonexistent" / "installed_plugins.json"
        plugin = ClaudeCodeMcp(missing_registry)

        result = UserScopeShadow(plugin).prune()

        assert result.kind is PruneKind.ABSENT
        assert claude_json.read_text() == original

    def test_file_absent_is_a_no_op(self, tmp_path: Path):
        """No ``~/.claude.json`` at all -> no-op, no file created."""
        claude_json = tmp_path / ".claude.json"
        plugin = self._configured_plugin(tmp_path)

        result = UserScopeShadow(plugin).prune()

        assert result.kind is PruneKind.ABSENT
        assert not claude_json.exists()

    def test_an_oversize_claude_json_still_gets_its_entry_stripped(
        self, tmp_path: Path
    ):
        """``~/.claude.json`` legitimately exceeds JsonFile's 1 MiB untrusted cap.

        Claude Code's own state file grows unbounded with session history
        (60+ MiB reported upstream); the strip must not silently no-op on a
        real, big file by applying the untrusted-config cap to a file this
        process trusts by convention.
        """
        claude_json = tmp_path / ".claude.json"
        padding = "x" * (JsonFile.MAX_BYTES + 1)
        claude_json.write_text(
            json.dumps(
                {
                    "mcpServers": {"quarry": {"command": "quarry", "args": ["mcp"]}},
                    "padding": padding,
                }
            ),
            encoding="utf-8",
        )
        assert claude_json.stat().st_size > JsonFile.MAX_BYTES
        plugin = self._configured_plugin(tmp_path)

        result = UserScopeShadow(plugin).prune()

        assert result.kind is PruneKind.REMOVED
        config = json.loads(claude_json.read_text())
        assert "quarry" not in config["mcpServers"]

    def test_an_unreadable_claude_json_is_reported_not_mistaken_for_clean(
        self, tmp_path: Path
    ):
        """Malformed JSON is UNREADABLE, distinct from ABSENT's "nothing to prune"."""
        claude_json = tmp_path / ".claude.json"
        claude_json.write_text("{not json", encoding="utf-8")
        plugin = self._configured_plugin(tmp_path)

        result = UserScopeShadow(plugin).prune()

        assert result.kind is PruneKind.UNREADABLE
        assert result.detail
        assert claude_json.read_text() == "{not json"

    def test_a_write_failure_is_reported_not_propagated(
        self, tmp_path: Path, monkeypatch: MP
    ):
        """A read-only home makes the strip's write fail; prune() must not raise.

        prune()'s contract is "a no-op, never an error" -- a propagating OSError
        would abort ``quarry uninstall`` before the service is removed, with the
        cosmetic shadow write as the hidden cause. The failure is reported as
        UNREADABLE (verification/strip did not complete), not a traceback.
        """
        home = tmp_path / "ro-home"
        home.mkdir()
        HomeOnly.apply(monkeypatch, home)
        claude_json = home / ".claude.json"
        claude_json.write_text(
            json.dumps({"mcpServers": {"quarry": {"command": "quarry"}}}),
            encoding="utf-8",
        )
        plugin = self._configured_plugin(tmp_path)
        home.chmod(0o500)  # read+execute, no write: AtomicFile.mkstemp fails here
        try:
            result = UserScopeShadow(plugin).prune()
        finally:
            home.chmod(0o700)

        assert result.kind is PruneKind.UNREADABLE
        assert result.detail


class TestConfigureClaudeDesktop:
    def test_desktop_not_installed(self, tmp_path: Path):
        result = ClaudeDesktopMcp(tmp_path / "nonexistent" / "config.json").configure()
        assert result.passed is False
        assert "not installed" in result.message

    def test_creates_new_config(self, tmp_path: Path):
        config_path = tmp_path / "claude_desktop_config.json"
        result = ClaudeDesktopMcp(config_path).configure()
        assert result.passed is True
        config = json.loads(config_path.read_text())
        server = config["mcpServers"]["quarry"]
        assert server["command"].endswith("quarry")
        assert server["args"] == ["mcp"]
        assert "mcp-proxy" not in json.dumps(server)

    def test_preserves_existing_servers(self, tmp_path: Path):
        config_path = tmp_path / "claude_desktop_config.json"
        existing = {"mcpServers": {"other": {"command": "npx", "args": ["other"]}}}
        config_path.write_text(json.dumps(existing))
        result = ClaudeDesktopMcp(config_path).configure()
        assert result.passed is True
        config = json.loads(config_path.read_text())
        assert "other" in config["mcpServers"]
        assert "quarry" in config["mcpServers"]


@pytest.mark.usefixtures("real_embedding_factory")
class TestRunInstall:
    _DL = "quarry.embeddings.OnnxEmbeddingBackend.download_model_files"

    def test_creates_data_directory(self, tmp_path: Path, monkeypatch: MP):
        HomeOnly.apply(monkeypatch, tmp_path)
        for name in (
            "HF_HUB_CACHE",
            "HUGGINGFACE_HUB_CACHE",
            "HF_HOME",
            "XDG_CACHE_HOME",
        ):
            monkeypatch.delenv(name, raising=False)
        _mock_install_deps(monkeypatch)
        with patch(self._DL) as mock_dl:
            mock_dl.return_value = ("/fake/model.onnx", "/fake/tokenizer.json")
            result = run_install()
        assert result == 0
        data_dir = tmp_path / ".punt-labs" / "quarry" / "data" / "default" / "lancedb"
        assert data_dir.is_dir()
        assert (tmp_path / ".punt-labs" / "quarry" / "cache").is_dir()

    def test_install_prunes_stray_entries_and_reports_the_outcome(
        self, tmp_path: Path, monkeypatch: MP, capsys: pytest.CaptureFixture[str]
    ):
        HomeOnly.apply(monkeypatch, tmp_path)
        _mock_install_deps(monkeypatch)
        pruned: list[bool] = []

        def fake_prune(_self: UserScopeShadow) -> PruneOutcome:
            pruned.append(True)
            return PruneOutcome(removed=("/old/project",))

        monkeypatch.setattr(UserScopeShadow, "prune", fake_prune)
        with patch(self._DL) as mock_dl:
            mock_dl.return_value = ("/fake/model.onnx", "/fake/tokenizer.json")
            run_install()

        out = capsys.readouterr().out
        assert pruned == [True]
        assert "removed 1 stray quarry MCP entry (/old/project)" in out

    def test_downloads_model(self, tmp_path: Path, monkeypatch: MP):
        HomeOnly.apply(monkeypatch, tmp_path)
        _mock_install_deps(monkeypatch)
        with patch(self._DL) as mock_dl:
            mock_dl.return_value = ("/fake/model.onnx", "/fake/tokenizer.json")
            run_install()
        # Called once for INT8 model, and optionally again for FP16 if CUDA
        # is available in the test environment.
        assert mock_dl.call_count >= 1

    def test_idempotent(self, tmp_path: Path, monkeypatch: MP):
        HomeOnly.apply(monkeypatch, tmp_path)
        for name in (
            "HF_HUB_CACHE",
            "HUGGINGFACE_HUB_CACHE",
            "HF_HOME",
            "XDG_CACHE_HOME",
        ):
            monkeypatch.delenv(name, raising=False)
        _mock_install_deps(monkeypatch)
        data_dir = tmp_path / ".punt-labs" / "quarry" / "data" / "default" / "lancedb"
        data_dir.mkdir(parents=True)
        cache = tmp_path / ".punt-labs" / "quarry" / "cache"
        cache.mkdir()
        (cache / "existing").write_text("keep")
        with patch(self._DL) as mock_dl:
            mock_dl.return_value = ("/fake/model.onnx", "/fake/tokenizer.json")
            result = run_install()
        assert result == 0
        assert data_dir.is_dir()
        assert (cache / "existing").read_text() == "keep"

    def test_provisions_override_instead_of_unavailable_default(
        self, tmp_path: Path, monkeypatch: MP
    ) -> None:
        HomeOnly.apply(monkeypatch, tmp_path)
        _mock_install_deps(monkeypatch)
        default = tmp_path / ".punt-labs" / "quarry" / "cache"
        default.parent.mkdir(parents=True)
        default.write_text("existing")
        selected = tmp_path / "hub"
        monkeypatch.setenv("HF_HUB_CACHE", str(selected))
        with patch(self._DL, return_value=("/fake/model.onnx", "/fake/tokenizer.json")):
            assert run_install() == 0
        assert selected.is_dir()
        assert default.read_text() == "existing"

    def test_gpu_restore_failed_marks_error(
        self, tmp_path: Path, monkeypatch: MP, capsys: pytest.CaptureFixture[str]
    ):
        """A genuine failure (RESTORE_FAILED) sets failed and prints a cross."""
        HomeOnly.apply(monkeypatch, tmp_path)
        _mock_install_deps(monkeypatch)
        with (
            patch(
                "quarry.gpu_runtime.GpuRuntime.ensure",
                return_value=GpuStatus.RESTORE_FAILED,
            ),
            patch(self._DL) as mock_dl,
        ):
            mock_dl.return_value = ("/fake/model.onnx", "/fake/tokenizer.json")
            result = run_install()
        assert result == 1
        captured = capsys.readouterr()
        assert "\u2717" in captured.out
        assert "CPU restore also failed" in captured.out

    def test_gpu_restored_warns_not_error(
        self, tmp_path: Path, monkeypatch: MP, capsys: pytest.CaptureFixture[str]
    ):
        """A recovered swap (RESTORED) warns but does not fail the install.

        RESTORED's message contains the word "failed", but the CPU runtime was
        restored and the daemon can start, so install returns 0 and the GPU
        line shows a warning glyph, not a cross.
        """
        HomeOnly.apply(monkeypatch, tmp_path)
        _mock_install_deps(monkeypatch)
        with (
            patch(
                "quarry.gpu_runtime.GpuRuntime.ensure",
                return_value=GpuStatus.RESTORED,
            ),
            patch(self._DL) as mock_dl,
        ):
            mock_dl.return_value = ("/fake/model.onnx", "/fake/tokenizer.json")
            result = run_install()
        assert result == 0
        captured = capsys.readouterr()
        assert "\u26a0" in captured.out
        assert "CPU restored" in captured.out
        assert "\u2717 onnxruntime" not in captured.out

    def test_gpu_cuda_unsupported_warns_with_detail(
        self, tmp_path: Path, monkeypatch: MP, capsys: pytest.CaptureFixture[str]
    ):
        """CUDA_UNSUPPORTED warns (\u26a0), passes install, and renders its detail.

        Design \u00a75 case 5: a GPU host with no importable onnxruntime-gpu build
        keeps CPU. The install must exit 0 with a warning glyph (not a cross),
        and the line must carry the ``install_detail`` clause pointing at the
        log for the detected vs supported CUDA majors \u2014 the CUDA-major-specific
        message the design requires ``quarry doctor``/install to render.
        """
        HomeOnly.apply(monkeypatch, tmp_path)
        _mock_install_deps(monkeypatch)
        with (
            patch(
                "quarry.gpu_runtime.GpuRuntime.ensure",
                return_value=GpuStatus.CUDA_UNSUPPORTED,
            ),
            patch(self._DL) as mock_dl,
        ):
            mock_dl.return_value = ("/fake/model.onnx", "/fake/tokenizer.json")
            result = run_install()
        assert result == 0
        captured = capsys.readouterr()
        # Warning glyph, not a cross \u2014 the daemon still runs on CPU.
        assert "\u26a0" in captured.out
        assert "\u2717" not in captured.out
        # The fixed status string \u2026
        assert "GPU present but CUDA unsupported" in captured.out
        # \u2026 plus the CUDA-major-specific install_detail clause.
        assert "no matching onnxruntime-gpu build" in captured.out

    @pytest.mark.parametrize(
        "status",
        [
            GpuStatus.INSTALLED,
            GpuStatus.CUDA_PRESENT,
            GpuStatus.NO_GPU,
            GpuStatus.NO_UV,
        ],
    )
    def test_gpu_happy_states_pass(
        self,
        status: GpuStatus,
        tmp_path: Path,
        monkeypatch: MP,
        capsys: pytest.CaptureFixture[str],
    ):
        """Non-failure states print a check and never fail the install."""
        HomeOnly.apply(monkeypatch, tmp_path)
        _mock_install_deps(monkeypatch)
        with (
            patch("quarry.gpu_runtime.GpuRuntime.ensure", return_value=status),
            patch(self._DL) as mock_dl,
        ):
            mock_dl.return_value = ("/fake/model.onnx", "/fake/tokenizer.json")
            result = run_install()
        assert result == 0
        captured = capsys.readouterr()
        assert f"\u2713 {status}" in captured.out

    def test_gpu_unexpected_exception_fails(
        self, tmp_path: Path, monkeypatch: MP, capsys: pytest.CaptureFixture[str]
    ):
        """A raised exception (not a GpuStatus) fails the install, never skips.

        Every legitimate outcome returns a GpuStatus. A raised OSError -- e.g.
        the uv binary vanishing mid-run after the CPU onnxruntime was already
        uninstalled -- is unexpected and may leave a broken runtime, so install
        must exit non-zero and print an error rather than a benign "Skipped".
        """
        HomeOnly.apply(monkeypatch, tmp_path)
        _mock_install_deps(monkeypatch)
        with (
            patch(
                "quarry.gpu_runtime.GpuRuntime.ensure",
                side_effect=OSError("uv binary vanished"),
            ),
            patch(self._DL) as mock_dl,
        ):
            mock_dl.return_value = ("/fake/model.onnx", "/fake/tokenizer.json")
            result = run_install()
        assert result == 1
        captured = capsys.readouterr()
        assert "✗ GPU runtime check failed" in captured.out
        assert "OSError" in captured.out
        assert "Skipped: OSError" not in captured.out

    def test_model_download_failure_returns_one(self, tmp_path: Path, monkeypatch: MP):
        HomeOnly.apply(monkeypatch, tmp_path)
        _mock_install_deps(monkeypatch)
        with patch(
            "quarry.embeddings.OnnxEmbeddingBackend.download_model_files",
            side_effect=RuntimeError("network error"),
        ):
            result = run_install()
        assert result == 1

    def test_optional_step_import_failure_skips_not_aborts(
        self, tmp_path: Path, monkeypatch: MP, capsys: pytest.CaptureFixture[str]
    ):
        """An import-time failure of an optional module skips its step, not aborts.

        The daemon registration is optional. Its module import lives INSIDE the
        callable passed to ``_run_optional_step``, so a failure to import
        ``quarry.service`` (here forced by blocking the module in ``sys.modules``)
        is caught by the step's ``try`` and prints "• Skipped" — the install
        continues and still returns 0.
        """
        import sys

        HomeOnly.apply(monkeypatch, tmp_path)
        _mock_install_deps(monkeypatch)
        # Force `from quarry.service import install` to raise ImportError: a None
        # entry in sys.modules makes the import machinery raise on lookup.
        monkeypatch.setitem(sys.modules, "quarry.service", None)
        with patch(self._DL) as mock_dl:
            mock_dl.return_value = ("/fake/model.onnx", "/fake/tokenizer.json")
            result = run_install()
        # The install did NOT abort — check_environment stub returns 0.
        assert result == 0
        captured = capsys.readouterr()
        # The optional daemon-registration step was skipped, not fatal.
        assert "• Skipped" in captured.out
        assert "Daemon registration is optional" in captured.out


class TestCheckUnlinkedCaptures:
    """Tests for the unlinked captures collection check."""

    @staticmethod
    def _run(
        tmp_path: Path,
        collections: list[str],
        registered: list[str],
    ) -> CheckResult:
        """Run the check with mocked collections and a real registry."""
        from datetime import UTC, datetime
        from unittest.mock import MagicMock

        from quarry.db.facade import Database
        from quarry.sync_registry import SyncRegistry

        db_path = tmp_path / "lancedb"
        db_path.mkdir()

        registry_path = tmp_path / "registry.db"
        conn = SyncRegistry(registry_path)
        now = datetime.now(UTC).isoformat()
        for index, name in enumerate(registered):
            sync_dir = tmp_path / f"dir{index}"
            sync_dir.mkdir()
            conn.execute(_INSERT_DIR, (str(sync_dir), name, now))
        conn.commit()
        conn.close()

        facade = MagicMock()
        facade.catalog.list_collections.return_value = [
            {"collection": name} for name in collections
        ]
        with patch.object(Database, "connect", return_value=facade):
            result: CheckResult = CaptureDiagnostics.unlinked(registry_path, db_path)
        return result

    def test_default_captures_fallback_not_flagged(self, tmp_path: Path) -> None:
        """default-captures is the live base-less fallback -- never unlinked."""
        result = self._run(tmp_path, collections=["default-captures"], registered=[])
        assert result.passed is True
        assert result.message == "all captures map to a registered base"

    def test_web_captures_bucket_not_flagged(self, tmp_path: Path) -> None:
        """web-captures is the WebFetch bucket -- directoryless by design, spared."""
        result = self._run(tmp_path, collections=["web-captures"], registered=[])
        assert result.passed is True
        assert "web-captures" not in result.message

    def test_unregistered_project_captures_is_unlinked(self, tmp_path: Path) -> None:
        """A <project>-captures with no <project> registration is unlinked."""
        result = self._run(tmp_path, collections=["myproj-captures"], registered=[])
        assert result.passed is False
        assert "myproj-captures" in result.message
        assert "unlinked" in result.message

    def test_virtual_buckets_excluded_but_real_unlinked_flagged(
        self, tmp_path: Path
    ) -> None:
        """The exclusion is precise: virtual buckets spared, real one flagged."""
        result = self._run(
            tmp_path,
            collections=["default-captures", "web-captures", "myproj-captures"],
            registered=[],
        )
        assert result.passed is False
        assert "myproj-captures" in result.message
        assert "default-captures" not in result.message
        assert "web-captures" not in result.message

    def test_registered_project_captures_not_flagged(self, tmp_path: Path) -> None:
        """A <project>-captures whose <project> is registered is not unlinked."""
        result = self._run(
            tmp_path,
            collections=["myproj-captures"],
            registered=["myproj"],
        )
        assert result.passed is True
        assert result.message == "all captures map to a registered base"

    def test_io_failure_returns_failed_result_not_raise(self, tmp_path: Path) -> None:
        """A broken DB must yield a failed CheckResult, not crash doctor."""
        from quarry.db.facade import Database

        db_path = tmp_path / "lancedb"
        db_path.mkdir()
        registry_path = tmp_path / "registry.db"
        registry_path.touch()

        boom = RuntimeError("corrupt lance table")
        with patch.object(Database, "connect", side_effect=boom):
            result = CaptureDiagnostics.unlinked(registry_path, db_path)

        assert result.passed is False
        assert "corrupt lance table" in result.message
        assert result.message.startswith("check failed")


class TestCheckShadowRepo:
    """States of CaptureDiagnostics.shadow_repo (the 'Shadow repo' doctor check)."""

    def _run(self, tmp_path: Path, config: object, repo: object) -> CheckResult:
        with (
            patch(
                "quarry.shadow.config.ShadowConfig.from_project", return_value=config
            ),
            patch("quarry.shadow.repo.ShadowRepo", return_value=repo),
        ):
            return CaptureDiagnostics.shadow_repo(str(tmp_path))

    def test_not_configured_when_no_block(self, tmp_path: Path) -> None:
        repo = MagicMock()
        repo.parent_tracked_captures.return_value = []
        result = self._run(tmp_path, None, repo)
        assert result.name == "Shadow repo"
        assert result.passed is True
        assert result.required is False
        assert "not configured" in result.message

    def test_not_configured_when_disabled(self, tmp_path: Path) -> None:
        config = MagicMock(enabled=False, remote="")
        repo = MagicMock()
        repo.parent_tracked_captures.return_value = []
        result = self._run(tmp_path, config, repo)
        assert result.passed is True
        assert "not configured" in result.message

    def test_parent_tracked_flagged_even_when_disabled(self, tmp_path: Path) -> None:
        # A capture committed to the PUBLIC repo is a leak regardless of whether
        # the shadow is enabled; doctor must flag it before the enable gate.
        config = MagicMock(enabled=False, remote="")
        repo = MagicMock()
        repo.parent_tracked_captures.return_value = [Path("session-old.md")]
        result = self._run(tmp_path, config, repo)
        assert result.passed is False
        assert result.required is True
        assert "git rm --cached" in result.message

    def test_parent_tracked_flagged_with_no_config(self, tmp_path: Path) -> None:
        repo = MagicMock()
        repo.parent_tracked_captures.return_value = [Path("session-old.md")]
        result = self._run(tmp_path, None, repo)
        assert result.passed is False
        assert result.required is True

    def test_parent_tracked_is_required_failure(self, tmp_path: Path) -> None:
        config = MagicMock(enabled=True, remote="git@h:o/r-quarry.git")
        repo = MagicMock()
        repo.parent_tracked_captures.return_value = [Path("session-old.md")]
        result = self._run(tmp_path, config, repo)
        assert result.passed is False
        assert result.required is True
        assert "git rm --cached" in result.message
        assert "filter-repo" in result.message

    def test_parent_tracked_enumeration_failure_is_required_failure(
        self, tmp_path: Path
    ) -> None:
        # git ls-files failing is unverifiable, not "no leak": doctor must
        # report a required failure (fail-CLOSED), never crash and never a
        # green check that could mask a tracked-capture leak.
        config = MagicMock(enabled=True, remote="git@h:o/r-quarry.git")
        repo = MagicMock(captures_dir=tmp_path / ".punt-labs/local/quarry/captures")
        repo.parent_tracked_captures.side_effect = RuntimeError(
            "parent capture enumeration failed: git ls-files exited 1"
        )
        result = self._run(tmp_path, config, repo)
        assert result.passed is False
        assert result.required is True
        assert "cannot verify parent-tracked captures" in result.message
        assert ".punt-labs/local/quarry/captures" in result.message  # the shadow repo

    def test_public_remote_refusal(self, tmp_path: Path) -> None:
        from quarry.shadow.visibility import Visibility

        config = MagicMock(enabled=True, remote="git@h:o/r-quarry.git")
        repo = MagicMock()
        repo.parent_tracked_captures.return_value = []
        repo.remote_visibility.return_value = Visibility.PUBLIC
        result = self._run(tmp_path, config, repo)
        assert result.passed is False
        assert result.required is False
        assert "PUBLIC" in result.message

    def test_not_bootstrapped(self, tmp_path: Path) -> None:
        from quarry.shadow.visibility import Visibility

        config = MagicMock(enabled=True, remote="git@h:o/r-quarry.git")
        repo = MagicMock()
        repo.parent_tracked_captures.return_value = []
        repo.remote_visibility.return_value = Visibility.PRIVATE
        repo.is_initialized = False
        result = self._run(tmp_path, config, repo)
        assert result.passed is False
        assert "bootstrapped" in result.message

    def test_dirty_unpushed(self, tmp_path: Path) -> None:
        from quarry.shadow.visibility import Visibility

        config = MagicMock(enabled=True, remote="git@h:o/r-quarry.git")
        repo = MagicMock()
        repo.parent_tracked_captures.return_value = []
        repo.remote_visibility.return_value = Visibility.PRIVATE
        repo.is_initialized = True
        repo.has_unpushed_commits.return_value = True
        result = self._run(tmp_path, config, repo)
        assert result.passed is False
        assert "unpushed" in result.message

    def test_in_sync(self, tmp_path: Path) -> None:
        from quarry.shadow.visibility import Visibility

        config = MagicMock(enabled=True, remote="git@h:o/r-quarry.git")
        repo = MagicMock()
        repo.parent_tracked_captures.return_value = []
        repo.remote_visibility.return_value = Visibility.PRIVATE
        repo.is_initialized = True
        repo.has_unpushed_commits.return_value = False
        result = self._run(tmp_path, config, repo)
        assert result.passed is True
        assert "in sync" in result.message

    def test_not_in_git_repo_is_informational_not_required(
        self, tmp_path: Path
    ) -> None:
        # Doctor run outside any git work tree: no parent repo a capture could
        # leak into, so this is informational (passes), never a required
        # failure — and the leak enumeration is never even attempted.
        repo = MagicMock()
        repo.parent_in_work_tree.return_value = False
        result = self._run(tmp_path, None, repo)
        assert result.passed is True
        assert result.required is False
        assert "not in a git repo" in result.message
        repo.parent_tracked_captures.assert_not_called()


class TestImportIsolation:
    """A broken dependency fails its own check; the report still completes."""

    @staticmethod
    def _break(monkeypatch: MP, *modules: str) -> None:
        for name in [m for m in sys.modules if m.startswith("quarry.db")]:
            monkeypatch.delitem(sys.modules, name)
        for module in modules:
            monkeypatch.setitem(sys.modules, module, None)

    def test_a_broken_huggingface_hub_fails_the_embedding_check_naming_it(
        self, monkeypatch: MP
    ) -> None:
        self._break(monkeypatch, "huggingface_hub")

        result = EmbeddingModel.check()

        assert result.passed is False
        assert "huggingface_hub" in result.message
        assert "reinstall quarry" in result.message

    @pytest.mark.parametrize(
        "module", ["quarry.db.facade", "quarry.db.schema", "pyarrow"]
    )
    def test_a_broken_database_module_fails_the_fts_check_naming_it(
        self, module: str, tmp_path: Path, monkeypatch: MP
    ) -> None:
        self._break(monkeypatch, module)

        result = FtsIndexCheck.check(tmp_path / "lancedb")

        assert result.passed is False
        assert result.required is False
        assert module in result.message

    def test_check_environment_completes_with_the_embedding_and_database_imports_broken(
        self, tmp_path: Path, monkeypatch: MP, capsys: pytest.CaptureFixture[str]
    ) -> None:
        HomeOnly.apply(monkeypatch, tmp_path)
        self._break(monkeypatch, "huggingface_hub", "quarry.db.facade")

        code = check_environment()

        assert code == 1  # the embedding model is a required check
        assert "cannot load huggingface_hub" in capsys.readouterr().out


@pytest.mark.usefixtures("real_embedding_factory")
class TestConfigureClaudeDesktopRobustness:
    @pytest.mark.parametrize(
        "text", ["{not json", "[]", '"a string"', '{"mcpServers": []}']
    )
    def test_a_config_it_cannot_use_is_reported_and_left_as_it_was(
        self, tmp_path: Path, text: str
    ) -> None:
        config_path = tmp_path / "claude_desktop_config.json"
        config_path.write_text(text)

        result = ClaudeDesktopMcp(config_path).configure()

        assert result.passed is False
        assert result.required is False
        assert config_path.read_text() == text

    def test_an_unreadable_config_is_reported(self, tmp_path: Path) -> None:
        config_path = tmp_path / "claude_desktop_config.json"
        config_path.mkdir()

        result = ClaudeDesktopMcp(config_path).configure()

        assert result.passed is False

    def test_a_failed_write_leaves_the_original_text_and_no_temp_file(
        self, tmp_path: Path
    ) -> None:
        config_path = tmp_path / "claude_desktop_config.json"
        config_path.write_text('{"mcpServers": {}}')
        with patch("os.replace", side_effect=OSError(errno.EIO, "injected")):
            result = ClaudeDesktopMcp(config_path).configure()

        assert result.passed is False
        assert config_path.read_text() == '{"mcpServers": {}}'
        assert not list(tmp_path.glob("*.tmp"))

    def test_install_goes_on_to_daemon_registration_after_a_malformed_config(
        self, tmp_path: Path, monkeypatch: MP, capsys: pytest.CaptureFixture[str]
    ) -> None:
        config_dir = tmp_path / "Library" / "Application Support" / "Claude"
        config_dir.mkdir(parents=True)
        (config_dir / "claude_desktop_config.json").write_text("{broken")
        registered: list[bool] = []

        def register() -> str:
            registered.append(True)
            return "registered"

        real_configure = ClaudeDesktopMcp.configure
        HomeOnly.apply(monkeypatch, tmp_path)
        _mock_install_deps(monkeypatch)
        monkeypatch.setattr(ClaudeDesktopMcp, "configure", real_configure)
        monkeypatch.setattr("quarry.service.install", register)
        with patch(TestRunInstall._DL) as mock_dl:
            mock_dl.return_value = ("/fake/model.onnx", "/fake/tokenizer.json")
            run_install()

        assert registered == [True]
        assert "Claude Desktop MCP" in capsys.readouterr().out


def _importer_that_raises(module: str, exc: BaseException) -> object:
    """Return an ``__import__`` that raises *exc* for *module* and defers otherwise."""
    real = builtins.__import__

    def fake(
        name: str,
        globals_: Mapping[str, object] | None = None,
        locals_: Mapping[str, object] | None = None,
        fromlist: Sequence[str] = (),
        level: int = 0,
    ) -> ModuleType:
        if name == module:
            raise exc
        return real(name, globals_, locals_, fromlist, level)

    return fake


class TestDoctorNeverCrashes:
    """Every way a damaged install can fail an import is a failed check."""

    def test_core_imports_survives_an_oserror_and_every_check_still_prints(
        self, tmp_path: Path, monkeypatch: MP, capsys: pytest.CaptureFixture[str]
    ) -> None:
        HomeOnly.apply(monkeypatch, tmp_path)
        monkeypatch.setattr(
            builtins, "__import__", _importer_that_raises("lancedb", OSError("dlopen"))
        )

        result = _check_imports()
        code = check_environment()

        assert result.passed is False
        assert "lancedb" in result.message
        assert code == 1
        out = capsys.readouterr().out
        for name in ("Python", "Data directory", "Core imports", "FTS index"):
            assert name in out

    @pytest.mark.parametrize(
        "exc",
        [
            OSError("libfoo.so: cannot open"),
            AttributeError("module has no attribute"),
            ValueError("bad abi"),
            RuntimeError("init failed"),
            ImportError("broken", name="libfoo"),
        ],
    )
    def test_a_native_import_failure_of_any_kind_is_a_failed_embedding_check(
        self, exc: Exception, monkeypatch: MP
    ) -> None:
        monkeypatch.setattr(
            builtins, "__import__", _importer_that_raises("huggingface_hub", exc)
        )

        result = EmbeddingModel.check()

        assert result.passed is False
        assert type(exc).__name__ in result.message
        assert "reinstall" not in result.message  # not simply missing

    def test_the_message_names_the_module_that_actually_failed(
        self, monkeypatch: MP
    ) -> None:
        exc = ModuleNotFoundError("No module named 'libfoo'", name="libfoo")
        monkeypatch.setattr(
            builtins, "__import__", _importer_that_raises("huggingface_hub", exc)
        )

        result = EmbeddingModel.check()

        assert "libfoo" in result.message
        assert "reinstall quarry" in result.message

    @pytest.mark.parametrize("exc", [ValueError("x"), RuntimeError("y"), OSError("z")])
    def test_a_native_import_failure_is_a_failed_fts_check(
        self, exc: Exception, tmp_path: Path, monkeypatch: MP
    ) -> None:
        for name in [m for m in sys.modules if m.startswith("quarry.db")]:
            monkeypatch.delitem(sys.modules, name)
        monkeypatch.setattr(
            builtins, "__import__", _importer_that_raises("quarry.db.facade", exc)
        )

        result = FtsIndexCheck.check(tmp_path / "lancedb")

        assert result.passed is False
        assert result.required is False
        assert "quarry.db" in result.message

    def test_a_cache_lookup_that_raises_is_a_failed_check(
        self, monkeypatch: MP
    ) -> None:
        def boom(*_a: object, **_k: object) -> str:
            raise OSError(errno.EIO, "disk\nsecond line")

        monkeypatch.setattr("huggingface_hub.try_to_load_from_cache", boom)

        result = EmbeddingModel.check()

        assert result.passed is False
        assert "cannot read the model cache" in result.message
        assert "second line" not in result.message  # first line only

    def test_a_permission_error_is_not_reported_as_a_missing_index(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "lancedb"
        db_path.mkdir()
        with patch(
            "quarry.db.facade.Database.connect",
            side_effect=PermissionError(errno.EACCES, "denied"),
        ):
            result = FtsIndexCheck.check(db_path)

        assert result.passed is False
        assert "missing" not in result.message
        assert "PermissionError" in result.message

    def test_a_missing_file_is_still_reported_as_missing(self, tmp_path: Path) -> None:
        db_path = tmp_path / "lancedb"
        db_path.mkdir()
        with patch(
            "quarry.db.facade.Database.connect",
            side_effect=FileNotFoundError(errno.ENOENT, "gone"),
        ):
            result = FtsIndexCheck.check(db_path)

        assert "missing" in result.message
        assert "FileNotFoundError" in result.message


class TestMcpConfigRobustness:
    def test_latin_1_bytes_in_the_desktop_config_say_not_utf_8(
        self, tmp_path: Path
    ) -> None:
        config_path = tmp_path / "claude_desktop_config.json"
        config_path.write_bytes(b'{"mcpServers": {"x": "\xff"}}')

        configured = ClaudeDesktopMcp(config_path).configure()
        checked = ClaudeDesktopMcp(config_path).check()

        assert "not UTF-8" in configured.message
        assert "not UTF-8" in checked.message
        assert config_path.read_bytes() == b'{"mcpServers": {"x": "\xff"}}'

    def test_a_fifo_is_refused_and_left_untouched(self, tmp_path: Path) -> None:
        config_path = tmp_path / "claude_desktop_config.json"
        os.mkfifo(config_path)

        configured = ClaudeDesktopMcp(config_path).configure()
        checked = ClaudeDesktopMcp(config_path).check()

        assert configured.passed is False
        assert "not a regular file" in configured.message
        assert "not a regular file" in checked.message
        assert stat.S_ISFIFO(config_path.stat().st_mode)

    def test_a_string_mcp_servers_does_not_match_by_substring(
        self, tmp_path: Path
    ) -> None:
        config_path = tmp_path / "claude_desktop_config.json"
        config_path.write_text('{"mcpServers": "xquarryx"}')

        result = ClaudeDesktopMcp(config_path).check()

        assert result.passed is False

    def test_a_latin_1_plugin_registry_is_a_failed_check(self, tmp_path: Path) -> None:
        registry = tmp_path / "installed_plugins.json"
        registry.write_bytes(b'{"plugins": {"\xff": []}}')

        result = ClaudeCodeMcp(registry).check()

        assert result.passed is False
        assert "not UTF-8" in result.message


class TestConfigureClaudeCodeNeverRaises:
    @pytest.mark.parametrize(
        "exc",
        [
            subprocess.TimeoutExpired(cmd="claude", timeout=1),
            FileNotFoundError(errno.ENOENT, "gone"),
            PermissionError(errno.EACCES, "denied"),
        ],
    )
    def test_a_claude_that_cannot_run_is_a_failed_result(
        self, exc: Exception, monkeypatch: MP
    ) -> None:
        monkeypatch.setattr(
            "quarry.claude_mcp_registration.shutil.which",
            lambda _name: "/usr/bin/claude",
        )

        def run(*_a: object, **_k: object) -> object:
            raise exc

        monkeypatch.setattr("quarry.claude_call.subprocess.run", run)

        result = ClaudeCodeMcp().configure()

        assert result.passed is False
        assert type(exc).__name__ in result.message

    def test_every_claude_call_has_a_timeout(self, monkeypatch: MP) -> None:
        seen: list[object] = []
        monkeypatch.setattr(
            "quarry.claude_mcp_registration.shutil.which",
            lambda _name: "/usr/bin/claude",
        )

        def run(argv: list[str], **kw: object) -> object:
            seen.append(kw.get("timeout"))
            return type("CP", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        monkeypatch.setattr("quarry.claude_call.subprocess.run", run)

        ClaudeCodeMcp().configure()

        assert seen
        assert all(isinstance(t, float) and t > 0 for t in seen)


class TestMcpCommands:
    """Each client registers ``quarry mcp`` directly, with no shim."""

    def test_claude_code_registers_the_bare_command(self, monkeypatch: MP) -> None:
        monkeypatch.setattr(
            "quarry.claude_mcp_registration.shutil.which",
            lambda _name: "/usr/bin/claude",
        )
        claude = _ScriptedClaude([(0, "")])
        monkeypatch.setattr("quarry.claude_call.subprocess.run", claude.run)

        ClaudeCodeMcp().configure()

        assert claude.calls[-1][-3:] == ["--", "quarry", "mcp"]
        assert "mcp-proxy" not in " ".join(claude.calls[-1])

    def test_desktop_registers_the_resolved_command(
        self, tmp_path: Path, monkeypatch: MP
    ) -> None:
        monkeypatch.setattr(
            "quarry.claude_mcp_registration.shutil.which",
            lambda name: f"/usr/local/bin/{name}",
        )
        config_path = tmp_path / "claude_desktop_config.json"

        ClaudeDesktopMcp(config_path).configure()

        server = json.loads(config_path.read_text())["mcpServers"]["quarry"]
        assert server == {"command": "/usr/local/bin/quarry", "args": ["mcp"]}


class TestEveryCheckRuns:
    def test_a_check_that_raises_is_a_failed_result_and_the_rest_still_run(
        self, tmp_path: Path, monkeypatch: MP, capsys: pytest.CaptureFixture[str]
    ) -> None:
        HomeOnly.apply(monkeypatch, tmp_path)

        def boom(settings: object) -> CheckResult:
            del settings
            msg = "daemon probe exploded"
            raise RuntimeError(msg)

        monkeypatch.setattr(DaemonDiagnostics, "reachability", boom)

        check_environment()

        out = capsys.readouterr().out
        assert "Daemon" in out
        assert "RuntimeError" in out
        assert "Recall telemetry" in out  # a check that runs after Daemon still ran

    def test_invalid_settings_fail_one_check_and_the_independent_ones_run(
        self, tmp_path: Path, monkeypatch: MP, capsys: pytest.CaptureFixture[str]
    ) -> None:
        HomeOnly.apply(monkeypatch, tmp_path)
        with monkeypatch.context() as bad:
            bad.setenv("INGEST_DRAIN_TIMEOUT_S", "not-a-number")
            code = check_environment()

        out = capsys.readouterr().out
        assert code == 1
        assert "invalid settings" in out
        assert "Core imports" in out

    def test_the_daemon_checks_are_skipped_not_reported_down_when_settings_are_bad(
        self, tmp_path: Path, monkeypatch: MP, capsys: pytest.CaptureFixture[str]
    ) -> None:
        HomeOnly.apply(monkeypatch, tmp_path)
        with monkeypatch.context() as bad:
            bad.setenv("INGEST_DRAIN_TIMEOUT_S", "not-a-number")
            check_environment()

        lines = capsys.readouterr().out.splitlines()
        for name in ("Daemon", "Serve token", "Fd headroom", "Stop timeout"):
            [line] = [candidate for candidate in lines if name in candidate]
            assert line.endswith("skipped (needs valid settings)"), line
        assert not any("not running" in line for line in lines)
        assert not any("not reachable" in line for line in lines)


def test_a_missing_package_version_is_unknown_not_a_crash(
    tmp_path: Path, monkeypatch: MP, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    def missing(_name: str) -> str:
        raise PackageNotFoundError

    monkeypatch.setattr("quarry.doctor.version", missing)

    check_environment()

    assert "punt-quarry unknown" in capsys.readouterr().out


class TestFinalizeExitCode:
    """check_environment exits 1 for a failing optimize, 0 for a stopped daemon."""

    @staticmethod
    def _exit_with(result: CheckResult) -> int:
        with patch("quarry.doctor._run_checks", return_value=[result]):
            return check_environment(_skip_header=True)

    def test_failing_optimize_exits_one(self) -> None:
        failing = CheckResult(
            name="Finalize", passed=False, message="optimize failing", required=True
        )
        assert self._exit_with(failing) == 1

    def test_stopped_daemon_exits_zero(self) -> None:
        stopped = CheckResult(
            name="Finalize", passed=False, message="daemon not running", required=False
        )
        assert self._exit_with(stopped) == 0
