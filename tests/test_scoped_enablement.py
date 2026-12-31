"""Scoped activation through the same transitions used by CLI and MCP."""

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from mcp_types import CallToolResult, TextContent

from quarry.enable import disable_project, enable_project
from quarry.enable_report import EnableReport
from quarry.enablement_state import Activation, Scope
from quarry.mcp_server import mcp
from quarry.scoped_enablement import ScopedEnablement
from tests.fake_registry_client import FakeRegistryClient
from tests.inert_git import INERT_KINDS, plant_inert_git


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout


def test_local_enable_without_baseline(tmp_path: Path) -> None:
    fake_registry_client = FakeRegistryClient()
    _git(tmp_path, "init", "-q")
    shared = tmp_path / "CLAUDE.md"
    shared.write_text("Shared prose\n")
    _git(tmp_path, "add", "CLAUDE.md")
    original = _git(tmp_path, "status", "--porcelain")

    enable_project(tmp_path, fake_registry_client)
    activation = Activation.at(tmp_path)
    assert activation.enabled
    assert activation.path == tmp_path / ".punt-labs/local/quarry/enabled"
    assert (
        "@.punt-labs/local/quarry/CLAUDE.md"
        in (tmp_path / "CLAUDE.local.md").read_text()
    )
    settings = json.loads((tmp_path / ".claude/settings.local.json").read_text())
    assert "mcp__quarry__*" in settings["permissions"]["allow"]
    assert not (tmp_path / ".gitignore").exists()
    watched = activation.path.stat().st_mtime_ns

    enable_project(tmp_path, fake_registry_client)
    assert activation.path.stat().st_mtime_ns == watched
    assert _git(tmp_path, "status", "--porcelain") == original

    disable_project(tmp_path, fake_registry_client)
    disable_project(tmp_path, fake_registry_client)
    assert not Activation.at(tmp_path).enabled
    assert fake_registry_client.deregistered[0].keep_data
    assert not fake_registry_client.deleted
    assert _git(tmp_path, "status", "--porcelain") == original


def test_local_disable_rejects_redirected_override(tmp_path: Path) -> None:
    client = FakeRegistryClient()
    _git(tmp_path, "init", "-q")
    enable_project(tmp_path, client)
    marker = tmp_path / ".punt-labs/local/quarry/disabled"
    marker.symlink_to(tmp_path / "other")
    with pytest.raises(ValueError, match="symlink"):
        disable_project(tmp_path, client)
    assert marker.is_symlink()
    assert Scope.LOCAL.file(tmp_path, "enabled").is_regular_file()
    assert not Activation.permits_watch(tmp_path)


def test_repeated_local_disable_survives_shared_marker_changes(tmp_path: Path) -> None:
    client = FakeRegistryClient()
    _git(tmp_path, "init", "-q")
    enable_project(tmp_path, client, scope=Scope.PROJECT)
    disable_project(tmp_path, client)
    marker = tmp_path / ".punt-labs/quarry/enabled"
    marker.unlink()
    disable_project(tmp_path, client)
    marker.touch()
    assert not Activation.permits_watch(tmp_path)
    enable_project(tmp_path, client)
    assert Activation.permits_watch(tmp_path)


def test_shared_override_opt_out_and_refresh(tmp_path: Path) -> None:
    fake_registry_client = FakeRegistryClient()
    _git(tmp_path, "init", "-q")
    enable_project(tmp_path, fake_registry_client, scope=Scope.PROJECT)
    guide = tmp_path / ".punt-labs/quarry/CLAUDE.md"
    guide.write_text("Pinned guide\n")
    enable_project(tmp_path, fake_registry_client, scope=Scope.PROJECT)
    assert guide.read_text() == "Pinned guide\n"
    enable_project(tmp_path, fake_registry_client, scope=Scope.PROJECT, refresh=True)
    assert guide.read_text() != "Pinned guide\n"

    result = disable_project(tmp_path, fake_registry_client)
    assert result.shared_guide
    assert Activation.at(tmp_path).reason == "personal override"
    assert not Activation.permits_watch(tmp_path)
    assert not fake_registry_client.deregistered
    project_result = enable_project(tmp_path, fake_registry_client, scope=Scope.PROJECT)
    assert Activation.at(tmp_path).reason == "personal override"
    assert "Quarry off: personal override" in EnableReport(project_result).lines()[0]
    enable_project(tmp_path, fake_registry_client)
    assert Activation.at(tmp_path).reason == "project enabled"
    assert not (tmp_path / "CLAUDE.local.md").exists()

    disable_project(tmp_path, fake_registry_client, scope=Scope.PROJECT, opt_out=True)
    assert Activation.at(tmp_path).reason == "project opt-out"
    with pytest.raises(ValueError, match="opt-out"):
        enable_project(tmp_path, fake_registry_client)
    enable_project(
        tmp_path, fake_registry_client, scope=Scope.PROJECT, clear_opt_out=True
    )
    assert Activation.at(tmp_path).enabled


def test_opt_out_blocks_subdirectory_but_not_nested_checkout(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    child = tmp_path / "child"
    child.mkdir()
    client = FakeRegistryClient()
    enable_project(child, client)
    disable_project(tmp_path, client, scope=Scope.PROJECT, opt_out=True)
    assert Activation.governing(child).reason == "project opt-out"
    with pytest.raises(ValueError, match="opted out"):
        enable_project(child, client)
    with pytest.raises(ValueError, match="opted out"):
        enable_project(child, client, scope=Scope.PROJECT, clear_opt_out=True)
    _git(child, "init", "-q")
    assert Activation.governing(child).enabled


@pytest.mark.parametrize("target", [".git", "missing"])
def test_a_dangling_git_link_below_an_opt_out_stays_blocked(
    tmp_path: Path, target: str
) -> None:
    """An unusable ``.git`` must never turn the data tools on under an opt-out."""
    _git(tmp_path, "init", "-q")
    disable_project(tmp_path, FakeRegistryClient(), scope=Scope.PROJECT, opt_out=True)
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".git").symlink_to(target)
    state = Activation.governing(project)
    assert (state.enabled, state.dormant_checkout) == (False, True)


@pytest.mark.parametrize("kind", INERT_KINDS)
def test_governing_walks_past_an_inert_git_entry(tmp_path: Path, kind: str) -> None:
    """A FIFO or empty ``.git`` is no checkout: the enabled checkout above governs."""
    _git(tmp_path, "init", "-q")
    enable_project(tmp_path, FakeRegistryClient())
    project = tmp_path / "proj"
    project.mkdir()
    plant_inert_git(project, kind)
    activation = Activation.governing(project)
    assert activation.enabled
    assert activation.path == tmp_path / ".punt-labs/local/quarry/enabled"


@pytest.mark.parametrize("kind", INERT_KINDS)
def test_opt_out_walks_past_an_inert_git_entry(tmp_path: Path, kind: str) -> None:
    _git(tmp_path, "init", "-q")
    disable_project(tmp_path, FakeRegistryClient(), scope=Scope.PROJECT, opt_out=True)
    project = tmp_path / "proj"
    project.mkdir()
    plant_inert_git(project, kind)
    assert Activation.opt_out(project) == tmp_path / ".punt-labs/quarry/opt-out"


@pytest.mark.parametrize("kind", INERT_KINDS)
def test_enabled_roots_walk_past_an_inert_git_entry(tmp_path: Path, kind: str) -> None:
    _git(tmp_path, "init", "-q")
    enable_project(tmp_path, FakeRegistryClient())
    project = tmp_path / "proj"
    project.mkdir()
    plant_inert_git(project, kind)
    trail = (project, tmp_path)
    assert list(Activation.enabled_roots(trail)) == [tmp_path]


def test_a_repository_git_dir_still_bounds_governing(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    enable_project(tmp_path, FakeRegistryClient())
    project = tmp_path / "proj"
    project.mkdir()
    _git(project, "init", "-q")
    assert not Activation.governing(project).enabled


@pytest.mark.parametrize("target", ["CLAUDE.local.md", ".claude/settings.local.json"])
def test_personal_enable_refuses_tracked_target(tmp_path: Path, target: str) -> None:
    fake_registry_client = FakeRegistryClient()
    _git(tmp_path, "init", "-q")
    path = tmp_path / target
    path.parent.mkdir(exist_ok=True)
    path.write_text("tracked\n")
    _git(tmp_path, "add", target)
    with pytest.raises(ValueError, match="tracked"):
        enable_project(tmp_path, fake_registry_client)
    assert path.read_text() == "tracked\n"
    assert not fake_registry_client.registered


def test_off_hook_exits_without_capture_output(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    result = subprocess.run(
        [sys.executable, "-m", "quarry._hook_entry", "session-start"],
        input=json.dumps({"cwd": str(tmp_path)}),
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout == result.stderr == ""


@pytest.mark.asyncio
async def test_off_mcp_does_not_dispatch_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git(tmp_path, "init", "-q")
    monkeypatch.chdir(tmp_path)
    result = await mcp.call_tool("find", {"query": "not dispatched"})
    assert isinstance(result, CallToolResult)
    assert isinstance(result.content[0], TextContent)
    assert "Quarry off" in result.content[0].text
    assert "quarry enable" in result.content[0].text


_OLD_RULES = ("Bash(quarry enable:*)", "Bash(quarry disable:*)")
_UNRELATED = "Bash(git push:*)"


def _seed_old_rules(root: Path, name: str) -> Path:
    path = root / ".claude" / name
    path.parent.mkdir(exist_ok=True)
    ask = [_UNRELATED, *_OLD_RULES]
    path.write_text(json.dumps({"permissions": {"ask": ask}}))
    return path


def _asks(path: Path) -> list[str]:
    ask: list[str] = json.loads(path.read_text())["permissions"]["ask"]
    return ask


def _shared_checkout(root: Path, client: FakeRegistryClient) -> None:
    _git(root, "init", "-q")
    enable_project(root, client, scope=Scope.PROJECT)


@pytest.mark.parametrize("scope", [Scope.LOCAL, Scope.PROJECT])
@pytest.mark.parametrize("action", [enable_project, disable_project])
def test_enable_and_disable_remove_old_ask_rules(
    tmp_path: Path, scope: Scope, action: Callable[..., object]
) -> None:
    client = FakeRegistryClient()
    _git(tmp_path, "init", "-q")
    enable_project(tmp_path, client, scope=scope)
    settings = _seed_old_rules(tmp_path, scope.settings)

    action(tmp_path, client, scope=scope)

    assert not set(_OLD_RULES) & set(_asks(settings))
    assert _UNRELATED in _asks(settings)


def test_personal_enable_under_project_marker_removes_old_ask_rules(
    tmp_path: Path,
) -> None:
    client = FakeRegistryClient()
    _shared_checkout(tmp_path, client)
    shared = _seed_old_rules(tmp_path, "settings.json")
    shared_before = shared.read_text()
    personal = _seed_old_rules(tmp_path, "settings.local.json")

    result = enable_project(tmp_path, client)

    assert json.loads(personal.read_text()) == {"permissions": {"ask": [_UNRELATED]}}
    assert shared.read_text() == shared_before
    assert result.permissions.changed == ()
    assert result.permissions.error == ""
    assert ".punt-import.lock" not in _git(tmp_path, "status", "--porcelain")


def test_personal_enable_under_project_marker_without_old_rules_writes_nothing(
    tmp_path: Path,
) -> None:
    client = FakeRegistryClient()
    _shared_checkout(tmp_path, client)
    personal = tmp_path / ".claude" / "settings.local.json"
    personal.write_text('{"theme":"dark"}')

    enable_project(tmp_path, client)

    assert personal.read_text() == '{"theme":"dark"}'
    assert not list(personal.parent.glob(".settings.local.json*"))


def test_personal_enable_reports_a_tracked_personal_settings_file(
    tmp_path: Path,
) -> None:
    client = FakeRegistryClient()
    _shared_checkout(tmp_path, client)
    personal = _seed_old_rules(tmp_path, "settings.local.json")
    before = personal.read_text()
    _git(tmp_path, "add", "-f", ".claude/settings.local.json")

    result = enable_project(tmp_path, client)

    assert "tracked" in result.permissions.error
    assert personal.read_text() == before


def test_failed_personal_enable_keeps_old_ask_rules(tmp_path: Path) -> None:
    _shared_checkout(tmp_path, FakeRegistryClient())
    personal = _seed_old_rules(tmp_path, "settings.local.json")
    before = personal.read_text()

    def refuse() -> None:
        raise OSError("daemon unreachable")

    with pytest.raises(OSError, match="daemon unreachable"):
        ScopedEnablement(tmp_path, Scope.LOCAL).enable(
            refresh=False, clear_opt_out=False, register=refuse
        )

    assert personal.read_text() == before


def test_invalid_personal_settings_is_reported_by_name(tmp_path: Path) -> None:
    client = FakeRegistryClient()
    _shared_checkout(tmp_path, client)
    (tmp_path / ".claude" / "settings.local.json").write_text("{broken")

    result = enable_project(tmp_path, client)

    assert ".claude/settings.local.json is not valid JSON" in (result.permissions.error)
