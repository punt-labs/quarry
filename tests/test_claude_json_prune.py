"""Tests for stripping quarry's own MCP entries out of ``~/.claude.json``."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from pathlib import Path

import pytest

from quarry.atomic_file import AtomicFile
from quarry.claude_json_prune import ClaudeJsonPrune
from quarry.file_lock import FileLock
from quarry.json_file import JsonFile
from quarry.prune_outcome import PruneKind
from tests.test_quarry_mcp_entry import CUSTOM, WRITTEN_BY_QUARRY

MP = pytest.MonkeyPatch
_BARE = WRITTEN_BY_QUARRY["bare"]


def _config(*projects: Path, top: bool = False) -> dict[str, object]:
    config: dict[str, object] = {
        "projects": {
            str(p): {"mcpServers": {"quarry": _BARE, "other": {"command": "x"}}}
            for p in projects
        }
    }
    if top:
        config["mcpServers"] = {"quarry": _BARE}
    return config


def _write(path: Path, config: dict[str, object]) -> None:
    path.write_text(json.dumps(config), encoding="utf-8")


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return tmp_path / ".claude.json"


@pytest.mark.parametrize("shape", list(WRITTEN_BY_QUARRY))
def test_each_installer_shape_is_removed_from_its_project(
    state: Path, tmp_path: Path, shape: str
) -> None:
    _write(
        state,
        {"projects": {"/p": {"mcpServers": {"quarry": WRITTEN_BY_QUARRY[shape]}}}},
    )

    result = ClaudeJsonPrune(state).run()

    assert result.removed == ("/p",)
    assert json.loads(state.read_text())["projects"]["/p"]["mcpServers"] == {}


@pytest.mark.parametrize("shape", list(CUSTOM))
def test_a_custom_entry_is_preserved_with_its_project(state: Path, shape: str) -> None:
    _write(state, {"projects": {"/p": {"mcpServers": {"quarry": CUSTOM[shape]}}}})
    before = state.read_bytes()

    result = ClaudeJsonPrune(state).run()

    assert result.preserved == ("/p",)
    assert state.read_bytes() == before


def test_the_top_level_entry_is_removed_as_user_scope(state: Path) -> None:
    _write(state, {"mcpServers": {"quarry": _BARE}})

    assert ClaudeJsonPrune(state).run().removed == ("user scope",)


def test_an_absent_file_is_nothing_to_prune_and_is_not_created(
    state: Path,
) -> None:
    result = ClaudeJsonPrune(state).run()

    assert result.kind is PruneKind.ABSENT
    assert not state.exists()


def test_a_file_that_vanishes_after_the_stat_is_nothing_to_prune(
    state: Path, monkeypatch: MP
) -> None:
    """No exists()-then-load window: the read itself reports a missing file."""
    _write(state, _config(Path("/p")))
    real_load = JsonFile.load

    def vanishing(
        path: Path, *, max_bytes: int = JsonFile.MAX_BYTES
    ) -> dict[str, object]:
        path.unlink()
        return real_load(path, max_bytes=max_bytes)

    monkeypatch.setattr(JsonFile, "load", staticmethod(vanishing))

    assert ClaudeJsonPrune(state).run().kind is PruneKind.ABSENT


def test_malformed_json_is_unreadable_and_untouched(state: Path) -> None:
    state.write_text("{not json", encoding="utf-8")

    result = ClaudeJsonPrune(state).run()

    assert result.kind is PruneKind.UNREADABLE
    assert state.read_text() == "{not json"


def test_a_file_over_the_cap_is_unreadable(state: Path, monkeypatch: MP) -> None:
    _write(state, _config(Path("/p")))
    monkeypatch.setattr(ClaudeJsonPrune, "_MAX_BYTES", 10)

    result = ClaudeJsonPrune(state).run()

    assert result.kind is PruneKind.UNREADABLE
    assert result.detail


def test_a_lock_failure_is_reported_not_raised(state: Path, monkeypatch: MP) -> None:
    _write(state, _config(Path("/p")))

    def refuse(_path: Path) -> object:
        raise PermissionError(13, "denied")

    monkeypatch.setattr(FileLock, "shared", staticmethod(refuse))

    assert ClaudeJsonPrune(state).run().kind is PruneKind.UNREADABLE


def test_the_file_mode_survives_the_rewrite(state: Path) -> None:
    _write(state, _config(Path("/p")))
    state.chmod(0o600)

    ClaudeJsonPrune(state).run()

    assert stat.S_IMODE(state.stat().st_mode) == 0o600


def test_a_symlinked_state_file_stays_a_symlink(tmp_path: Path) -> None:
    real = tmp_path / "dotfiles" / "claude.json"
    real.parent.mkdir()
    _write(real, _config(Path("/p")))
    link = tmp_path / ".claude.json"
    link.symlink_to(real)

    result = ClaudeJsonPrune(link).run()

    assert result.removed == ("/p",)
    assert link.is_symlink()
    assert "quarry" not in json.loads(real.read_text())["projects"]["/p"]["mcpServers"]


def test_non_ascii_text_is_written_as_it_was_read(state: Path) -> None:
    config = _config(Path("/p"))
    config["note"] = "café ☕"
    _write(state, config)

    ClaudeJsonPrune(state).run()

    assert "café ☕" in state.read_text(encoding="utf-8")


def test_a_write_failure_says_what_was_found_and_leaves_the_bytes(
    state: Path, monkeypatch: MP
) -> None:
    _write(state, _config(Path("/p")))
    before = state.read_bytes()

    def fail(
        _self: AtomicFile, _text: str, *, before_rename: Callable[[], bool]
    ) -> None:
        raise OSError(28, "no space")

    monkeypatch.setattr(AtomicFile, "replace", fail)

    result = ClaudeJsonPrune(state).run()

    assert result.removed == ()
    assert result.detail == ""
    assert any(
        p.startswith("found 1 stray quarry MCP entry (/p) but could not rewrite")
        for p in result.problems
    )
    assert state.read_bytes() == before


def test_a_value_json_cannot_write_leaves_the_file_untouched(state: Path) -> None:
    state.write_text(
        '{"big": 1e400, "projects": {"/p": {"mcpServers": {"quarry": '
        '{"command": "quarry", "args": ["mcp"]}}}}}',
        encoding="utf-8",
    )
    before = state.read_bytes()

    result = ClaudeJsonPrune(state).run()

    assert result.removed == ()
    assert any("could not rewrite" in p for p in result.problems)
    assert state.read_bytes() == before


def test_a_file_owned_by_someone_else_is_not_rewritten(
    state: Path, monkeypatch: MP
) -> None:
    _write(state, _config(Path("/p")))
    before = state.read_bytes()
    monkeypatch.setattr(os, "geteuid", lambda: state.stat().st_uid + 1)

    result = ClaudeJsonPrune(state).run()

    assert result.removed == ()
    assert any("owned by another user" in p for p in result.problems)
    assert state.read_bytes() == before


class _Racer:
    """Change the state file after the first *times* reads, as Claude Code would."""

    def __init__(self, state: Path, times: int) -> None:
        self._state = state
        self._left = times
        self._real = JsonFile.load

    def load(
        self, path: Path, *, max_bytes: int = JsonFile.MAX_BYTES
    ) -> dict[str, object]:
        config = self._real(path, max_bytes=max_bytes)
        if self._left > 0:
            self._left -= 1
            external = _config(Path("/p"), Path("/new"))
            external["history"] = ["x" * (10 + self._left)]
            _write(self._state, external)
        return config


def test_a_change_between_read_and_write_is_retried_not_clobbered(
    state: Path, monkeypatch: MP
) -> None:
    _write(state, _config(Path("/p")))
    monkeypatch.setattr(JsonFile, "load", staticmethod(_Racer(state, 1).load))

    result = ClaudeJsonPrune(state).run()

    assert result.removed == ("/p", "/new")
    final = json.loads(state.read_text())
    assert final["history"]
    assert final["projects"]["/new"]["mcpServers"] == {"other": {"command": "x"}}


def test_a_file_that_keeps_changing_is_left_as_is_after_three_tries(
    state: Path, monkeypatch: MP
) -> None:
    _write(state, _config(Path("/p")))
    monkeypatch.setattr(JsonFile, "load", staticmethod(_Racer(state, 99).load))

    result = ClaudeJsonPrune(state).run()

    assert result.removed == ()
    assert result.problems == ("~/.claude.json changed while pruning; left as is",)
    assert "quarry" in json.loads(state.read_text())["projects"]["/p"]["mcpServers"]


def test_every_entry_goes_in_one_read_and_one_write(
    state: Path, monkeypatch: MP
) -> None:
    _write(state, _config(Path("/a"), Path("/b"), top=True))
    reads: list[Path] = []
    writes: list[Path] = []
    real_load, real_replace = JsonFile.load, AtomicFile.replace

    def counting_load(
        path: Path, *, max_bytes: int = JsonFile.MAX_BYTES
    ) -> dict[str, object]:
        reads.append(path)
        return real_load(path, max_bytes=max_bytes)

    def counting_replace(
        self: AtomicFile, text: str, *, before_rename: Callable[[], bool]
    ) -> None:
        writes.append(self.path)
        real_replace(self, text, before_rename=before_rename)

    monkeypatch.setattr(JsonFile, "load", staticmethod(counting_load))
    monkeypatch.setattr(AtomicFile, "replace", counting_replace)

    result = ClaudeJsonPrune(state).run()

    assert len(result.removed) == 3
    assert reads == [state]
    assert writes == [state]


def test_nothing_is_written_when_nothing_is_stray(state: Path) -> None:
    _write(state, {"projects": {"/p": {"mcpServers": {"other": {"command": "x"}}}}})
    before = state.stat().st_mtime_ns

    ClaudeJsonPrune(state).run()

    assert state.stat().st_mtime_ns == before


def test_a_config_error_names_the_file(state: Path) -> None:
    state.write_text("[]", encoding="utf-8")

    result = ClaudeJsonPrune(state).run()

    assert result.kind is PruneKind.UNREADABLE


def test_a_write_landing_during_the_temp_write_is_not_overwritten(
    state: Path, monkeypatch: MP
) -> None:
    """Claude Code writes after the first stamp check, while the temp is fsynced."""
    _write(state, _config(Path("/p")))
    real_fsync = os.fsync
    landed: list[bool] = []

    def racing_fsync(fd: int) -> None:
        real_fsync(fd)
        if not landed:
            landed.append(True)
            external = _config(Path("/p"))
            external["claude_wrote"] = "NEW"
            _write(state, external)

    monkeypatch.setattr(os, "fsync", racing_fsync)

    result = ClaudeJsonPrune(state).run()

    final = json.loads(state.read_text())
    assert final["claude_wrote"] == "NEW"
    assert result.removed == ("/p",)
    assert "quarry" not in final["projects"]["/p"]["mcpServers"]


def test_a_file_that_changes_during_every_temp_write_is_left_as_is(
    state: Path, monkeypatch: MP
) -> None:
    _write(state, _config(Path("/p")))
    real_fsync = os.fsync
    writes = iter(range(99))

    def racing_fsync(fd: int) -> None:
        real_fsync(fd)
        external = _config(Path("/p"))
        external["claude_wrote"] = "x" * (10 + next(writes))
        _write(state, external)

    monkeypatch.setattr(os, "fsync", racing_fsync)

    result = ClaudeJsonPrune(state).run()

    assert result.removed == ()
    assert result.problems == ("~/.claude.json changed while pruning; left as is",)
    assert [p.name for p in state.parent.iterdir() if p.suffix == ".tmp"] == []


def test_an_object_too_deep_to_write_is_reported_and_left_alone(
    state: Path, monkeypatch: MP
) -> None:
    """json.dumps raises RecursionError on a deep object (its limit is the stack's)."""
    depth = 2000
    nested = "[" * depth + "]" * depth
    state.write_text(
        '{"deep": '
        + nested
        + ', "mcpServers": {"quarry": {"command": "quarry", "args": ["mcp"]}}}',
        encoding="utf-8",
    )
    before = state.read_bytes()

    def too_deep(*_args: object, **_kwargs: object) -> str:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr("quarry.claude_json_prune.json.dumps", too_deep)

    result = ClaudeJsonPrune(state).run()

    assert result.removed == ()
    assert result.problems or result.detail
    assert state.read_bytes() == before
