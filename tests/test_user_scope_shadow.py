"""Tests for pruning quarry leftovers: per-project MCP entries and project plugins."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Self

import pytest

from quarry.atomic_file import AtomicFile
from quarry.doctor_mcp import ClaudeCodeMcp
from quarry.json_file import JsonFile
from quarry.shadow_prune import ShadowPrune, ShadowPruneKind
from quarry.user_scope_shadow import UserScopeShadow
from tests.test_quarry_mcp_entry import CUSTOM, WRITTEN_BY_QUARRY

MP = pytest.MonkeyPatch
_KEY = "quarry@punt-labs"
_UNINSTALL = ("plugin", "uninstall", _KEY, "--scope", "project")


class _FakeClaude:
    """A fake ``claude``: records each (argv, cwd) and returns a scripted result."""

    __slots__ = ("_calls", "_raises", "_returncode", "_stderr")

    _calls: list[tuple[tuple[str, ...], Path]]
    _returncode: int
    _raises: BaseException | None
    _stderr: str

    def __new__(
        cls,
        returncode: int = 0,
        stderr: str = "",
        raises: BaseException | None = None,
    ) -> Self:
        self = super().__new__(cls)
        self._calls = []
        self._returncode = returncode
        self._stderr = stderr
        self._raises = raises
        return self

    def __call__(
        self, argv: tuple[str, ...], cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        self._calls.append((tuple(argv), cwd))
        if self._raises is not None:
            raise self._raises
        return subprocess.CompletedProcess(
            list(argv), self._returncode, stdout="", stderr=self._stderr
        )

    @property
    def calls(self) -> list[tuple[tuple[str, ...], Path]]:
        return self._calls


class _Machine:
    """A tmp_path machine: ``~/.claude.json``, the plugin registry, a user plugin."""

    __slots__ = ("_root",)

    _root: Path

    def __new__(cls, root: Path) -> Self:
        self = super().__new__(cls)
        self._root = root
        return self

    @property
    def claude_json(self) -> Path:
        return self._root / ".claude.json"

    @property
    def registry(self) -> Path:
        return self._root / ".claude" / "plugins" / "installed_plugins.json"

    def project(self, name: str) -> Path:
        path = self._root / "work" / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def write_claude_json(self, config: dict[str, object]) -> None:
        self.claude_json.write_text(json.dumps(config), encoding="utf-8")

    def write_registry(self, extra: list[dict[str, object]] | None = None) -> None:
        install = self._root / "cache" / "quarry" / "4.0.0"
        manifest = install / ".claude-plugin" / "plugin.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(
            json.dumps({"mcpServers": {"quarry": {"command": "quarry"}}}),
            encoding="utf-8",
        )
        user: dict[str, object] = {
            "scope": "user",
            "version": "4.0.0",
            "installPath": str(install),
        }
        self.registry.parent.mkdir(parents=True, exist_ok=True)
        self.registry.write_text(
            json.dumps({"version": 2, "plugins": {_KEY: [user, *(extra or [])]}}),
            encoding="utf-8",
        )

    def shadow(self, claude: _FakeClaude | None = None) -> UserScopeShadow:
        return UserScopeShadow(
            ClaudeCodeMcp(self.registry), self.claude_json, claude or _FakeClaude()
        )


@pytest.fixture
def machine(tmp_path: Path) -> _Machine:
    return _Machine(tmp_path)


def _project_install(path: Path, version: str = "3.9.1") -> dict[str, object]:
    return {
        "scope": "project",
        "projectPath": str(path),
        "version": version,
        "installPath": "/gone",
    }


def _servers_of(claude_json: Path, project: Path) -> dict[str, object]:
    config = json.loads(claude_json.read_text(encoding="utf-8"))
    return dict(config["projects"][str(project)]["mcpServers"])


@pytest.mark.parametrize("shape", list(WRITTEN_BY_QUARRY))
def test_each_legacy_per_project_entry_is_removed(
    machine: _Machine, shape: str
) -> None:
    project = machine.project("app")
    machine.write_claude_json(
        {
            "projects": {
                str(project): {
                    "mcpServers": {
                        "quarry": WRITTEN_BY_QUARRY[shape],
                        "other": {"command": "other-tool"},
                    },
                    "history": ["keep me"],
                }
            }
        }
    )
    machine.write_registry()

    result = machine.shadow().prune()

    assert result.removed == (str(project),)
    assert _servers_of(machine.claude_json, project) == {
        "other": {"command": "other-tool"}
    }
    config = json.loads(machine.claude_json.read_text(encoding="utf-8"))
    assert config["projects"][str(project)]["history"] == ["keep me"]


def test_every_project_entry_goes_in_one_read_and_one_write(
    machine: _Machine, monkeypatch: MP
) -> None:
    projects = [machine.project(name) for name in ("a", "b", "c")]
    machine.write_claude_json(
        {
            "projects": {
                str(p): {"mcpServers": {"quarry": WRITTEN_BY_QUARRY["bare"]}}
                for p in projects
            },
            "mcpServers": {"quarry": WRITTEN_BY_QUARRY["bare"]},
        }
    )
    machine.write_registry()
    reads: list[Path] = []
    writes: list[Path] = []
    real_load = JsonFile.load
    real_replace = AtomicFile.replace

    def counting_load(
        path: Path, *, max_bytes: int = JsonFile.MAX_BYTES
    ) -> dict[str, object]:
        reads.append(path)
        return real_load(path, max_bytes=max_bytes)

    def counting_replace(self: AtomicFile, text: str) -> None:
        writes.append(self.path)
        real_replace(self, text)

    monkeypatch.setattr(JsonFile, "load", staticmethod(counting_load))
    monkeypatch.setattr(AtomicFile, "replace", counting_replace)

    result = machine.shadow().prune()

    assert len(result.removed) == 4
    assert reads.count(machine.claude_json) == 1
    assert writes == [machine.claude_json]


@pytest.mark.parametrize("shape", list(CUSTOM))
def test_a_custom_project_entry_is_preserved_and_names_its_project(
    machine: _Machine, shape: str
) -> None:
    project = machine.project("custom")
    machine.write_claude_json(
        {"projects": {str(project): {"mcpServers": {"quarry": CUSTOM[shape]}}}}
    )
    machine.write_registry()

    result = machine.shadow().prune()

    assert result.preserved == (str(project),)
    assert result.removed == ()
    assert _servers_of(machine.claude_json, project) == {"quarry": CUSTOM[shape]}
    assert str(project) in result.message()


def test_a_preserved_entry_does_not_stop_the_others_being_removed(
    machine: _Machine,
) -> None:
    mine, theirs = machine.project("mine"), machine.project("theirs")
    machine.write_claude_json(
        {
            "projects": {
                str(mine): {"mcpServers": {"quarry": WRITTEN_BY_QUARRY["bare"]}},
                str(theirs): {"mcpServers": {"quarry": CUSTOM["remote-url"]}},
            }
        }
    )
    machine.write_registry()

    result = machine.shadow().prune()

    assert result.removed == (str(mine),)
    assert result.preserved == (str(theirs),)
    assert result.kind is ShadowPruneKind.REMOVED


def test_the_top_level_entry_is_still_removed(machine: _Machine) -> None:
    machine.write_claude_json({"mcpServers": {"quarry": WRITTEN_BY_QUARRY["bare"]}})
    machine.write_registry()

    result = machine.shadow().prune()

    assert result.removed == ("user scope",)
    assert json.loads(machine.claude_json.read_text(encoding="utf-8")) == {
        "mcpServers": {}
    }


def test_nothing_is_written_when_there_is_nothing_to_prune(
    machine: _Machine,
) -> None:
    project = machine.project("clean")
    machine.write_claude_json(
        {"projects": {str(project): {"mcpServers": {"other": {"command": "x"}}}}}
    )
    machine.write_registry()
    before = machine.claude_json.stat().st_mtime_ns

    result = machine.shadow().prune()

    assert result.kind is ShadowPruneKind.ABSENT
    assert machine.claude_json.stat().st_mtime_ns == before


def test_without_the_user_scope_plugin_nothing_is_touched(
    machine: _Machine,
) -> None:
    project = machine.project("app")
    machine.write_claude_json(
        {
            "projects": {
                str(project): {"mcpServers": {"quarry": WRITTEN_BY_QUARRY["bare"]}}
            }
        }
    )
    original = machine.claude_json.read_text(encoding="utf-8")
    # A registry holding only a project-scope install: not a user-scope plugin.
    machine.registry.parent.mkdir(parents=True, exist_ok=True)
    machine.registry.write_text(
        json.dumps({"plugins": {_KEY: [_project_install(project)]}}), encoding="utf-8"
    )
    claude = _FakeClaude()

    result = machine.shadow(claude).prune()

    assert result.kind is ShadowPruneKind.ABSENT
    assert machine.claude_json.read_text(encoding="utf-8") == original
    assert claude.calls == []


def test_malformed_claude_json_is_unreadable_and_left_alone(
    machine: _Machine,
) -> None:
    machine.claude_json.write_text("{not json", encoding="utf-8")
    machine.write_registry()

    result = machine.shadow().prune()

    assert result.kind is ShadowPruneKind.UNREADABLE
    assert result.detail
    assert machine.claude_json.read_text(encoding="utf-8") == "{not json"


def test_a_project_scope_install_is_uninstalled_through_claude_in_its_directory(
    machine: _Machine,
) -> None:
    older, newer = machine.project("older"), machine.project("newer")
    machine.write_registry([_project_install(older), _project_install(newer, "4.0.0")])
    registry_before = machine.registry.read_text(encoding="utf-8")
    claude = _FakeClaude()

    result = machine.shadow(claude).prune()

    assert claude.calls == [(_UNINSTALL, older), (_UNINSTALL, newer)]
    assert result.uninstalled == (str(older), str(newer))
    assert machine.registry.read_text(encoding="utf-8") == registry_before


def test_a_project_install_whose_directory_is_gone_is_skipped_and_reported(
    machine: _Machine, tmp_path: Path
) -> None:
    gone = tmp_path / "work" / "deleted"
    machine.write_registry([_project_install(gone)])
    claude = _FakeClaude()

    result = machine.shadow(claude).prune()

    assert claude.calls == []
    assert result.uninstalled == ()
    assert any(str(gone) in problem for problem in result.problems)


@pytest.mark.parametrize(
    "claude",
    [
        _FakeClaude(returncode=1, stderr="no such install"),
        _FakeClaude(raises=subprocess.TimeoutExpired(["claude"], 60.0)),
        _FakeClaude(raises=OSError("exec format error")),
    ],
    ids=["nonzero-exit", "timeout", "oserror"],
)
def test_a_failing_uninstall_is_reported_never_raised(
    machine: _Machine, claude: _FakeClaude
) -> None:
    project = machine.project("stubborn")
    machine.write_registry([_project_install(project)])

    result = machine.shadow(claude).prune()

    assert result.uninstalled == ()
    assert any(str(project) in problem for problem in result.problems)


def test_one_failed_uninstall_does_not_stop_the_next(machine: _Machine) -> None:
    first, second = machine.project("first"), machine.project("second")
    machine.write_registry([_project_install(first), _project_install(second)])
    outcomes = iter([1, 0])

    def flaky(argv: tuple[str, ...], cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(argv), next(outcomes), "", "boom")

    result = UserScopeShadow(
        ClaudeCodeMcp(machine.registry), machine.claude_json, flaky
    ).prune()

    assert result.uninstalled == (str(second),)
    assert any(str(first) in problem for problem in result.problems)


def test_a_project_install_without_a_project_path_is_reported(
    machine: _Machine,
) -> None:
    machine.write_registry([{"scope": "project", "version": "3.9.1"}])
    claude = _FakeClaude()

    result = machine.shadow(claude).prune()

    assert claude.calls == []
    assert result.problems


class TestShadowPruneMessage:
    def test_counts_and_paths_of_what_was_removed(self) -> None:
        message = ShadowPrune(removed=("/a", "/b"), uninstalled=("/c",)).message()

        assert "removed 2 stray quarry MCP entries (/a, /b)" in message
        assert "uninstalled 1 project-scope quarry plugin install (/c)" in message

    def test_preserved_entries_are_named_with_their_projects(self) -> None:
        message = ShadowPrune(preserved=("/x",)).message()

        assert "left 1 custom 'quarry' MCP entry" in message
        assert "/x" in message

    def test_nothing_to_prune_says_so(self) -> None:
        assert ShadowPrune().message() == "nothing to prune"

    def test_the_check_always_passes_and_is_not_required(self) -> None:
        result = ShadowPrune(problems=("/p: boom",)).as_check_result()

        assert result.passed is True
        assert result.required is False
        assert result.name == "Stray quarry MCP entries"
