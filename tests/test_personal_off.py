"""Personal disable when the normal checkout marker cannot be saved."""

from __future__ import annotations

import asyncio
import errno
import os
import subprocess
import sys
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from quarry.enable import disable_project, enable_project
from quarry.enablement_state import Activation, EnabledMarker, Scope
from quarry.home_paths import HomeUnresolvedError, QuarryHome
from quarry.personal_off import PersonalOff
from quarry.safe_paths import SafeRepoPath
from tests.fake_registry_client import FakeRegistryClient

if TYPE_CHECKING:
    from pathlib import Path


def test_restart_without_home_does_not_bypass_personal_disable(tmp_path: Path) -> None:
    EnabledMarker(tmp_path).write()
    PersonalOff(tmp_path).hold()
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os, sys
from pathlib import Path
from quarry.enablement_state import Activation
root = Path(sys.argv[1])
home = os.environ.pop('TEST_REAL_HOME')
print(Activation.governing(root / 'subdir').describe())
print(Activation.permits_watch(root))
os.environ['HOME'] = home
print(Activation.permits_watch(root))
""",
            str(tmp_path),
        ],
        env=dict(os.environ, HOME="", TEST_REAL_HOME=str(QuarryHome.home())),
        text=True,
        capture_output=True,
        check=True,
    )
    state, during, after = result.stdout.splitlines()
    assert during == after == "False"
    assert "unavailable" in state and "Quarry off" in state
    assert result.stderr.count("personal override") == 1
    assert "HOME" in result.stderr
    assert str(tmp_path) not in result.stderr


@pytest.mark.parametrize("scope", list(Scope))
def test_no_home_pauses_only_checkout_automation(
    tmp_path: Path, scope: Scope, caplog: pytest.LogCaptureFixture
) -> None:
    checkout = tmp_path / "checkout"
    docs = tmp_path / "standalone"
    docs.mkdir()
    EnabledMarker(checkout, scope).write()
    assert Activation.permits_watch(checkout)
    with patch.object(QuarryHome, "home", side_effect=HomeUnresolvedError("private")):
        assert not Activation.permits_watch(checkout)
        assert not Activation.governing(checkout).enabled
        assert not list(Activation.enabled_roots((checkout,)))
        assert Activation.permits_watch(docs)
    assert Activation.permits_watch(checkout)
    assert "private" not in caplog.text
    assert "HOME" in caplog.text


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_unreadable_override_directory_is_not_absence(tmp_path: Path) -> None:
    EnabledMarker(tmp_path).write()
    PersonalOff(tmp_path).hold()
    saved = QuarryHome.root() / "disabled"
    saved.chmod(0)
    try:
        assert not Activation.permits_watch(tmp_path)
        assert "unavailable" in Activation.at(tmp_path).describe()
    finally:
        saved.chmod(0o755)
    assert not Activation.permits_watch(tmp_path)
    PersonalOff(tmp_path).clear()
    assert Activation.permits_watch(tmp_path)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_unreadable_home_refuses_enable_before_registration(tmp_path: Path) -> None:
    client = FakeRegistryClient()
    EnabledMarker(tmp_path).write()
    PersonalOff(tmp_path).hold()
    saved = QuarryHome.root() / "disabled"
    saved.chmod(0)
    try:
        with pytest.raises(OSError, match="remains off"):
            enable_project(tmp_path, client)
        assert not client.registered
    finally:
        saved.chmod(0o755)
    assert not Activation.permits_watch(tmp_path)
    enable_project(tmp_path, client)
    assert Activation.permits_watch(tmp_path)


def test_retry_reports_safe_reason_and_remedy(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    failure = OSError(errno.ENOSPC, "sensitive file name")
    off = PersonalOff(tmp_path)
    with (
        patch.object(SafeRepoPath, "write_atomic", side_effect=failure),
        patch("quarry.personal_off.threading.Timer") as timer,
    ):
        message = off.hold()
        _, callback, args = timer.call_args.args
        caplog.clear()
        callback(*args)
    off.clear()
    assert "ENOSPC" in caplog.text and "2s" in caplog.text
    assert "free space" in caplog.text.lower()
    assert "ENOSPC" in message and "restart" in message
    assert "sensitive file name" not in message + caplog.text


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("local_marker", [False, True])
def test_unlink_after_preflight_fails_before_registration(
    tmp_path: Path, *, shared: bool, local_marker: bool
) -> None:
    client = FakeRegistryClient()
    if shared:
        EnabledMarker(tmp_path, Scope.PROJECT).write()
    disabled = Scope.LOCAL.file(tmp_path, "disabled")
    if local_marker:
        disabled.create_exclusive("", mode=0o644)
    PersonalOff(tmp_path).hold()
    remove = SafeRepoPath.remove

    def refuse_home(file: SafeRepoPath) -> bool:
        if file.path.parent == QuarryHome.root() / "disabled":
            raise PermissionError(errno.EACCES, "denied")
        return remove(file)

    with (
        patch.object(SafeRepoPath, "remove", refuse_home),
        pytest.raises(OSError) as err,
    ):
        enable_project(tmp_path, client)
    assert not client.registered
    assert not Scope.LOCAL.file(tmp_path, "enabled").is_regular_file()
    assert not (tmp_path / ".claude/settings.local.json").exists()
    assert not (tmp_path / "CLAUDE.local.md").exists()
    assert not local_marker or disabled.is_regular_file()
    assert PersonalOff.active(tmp_path)
    assert not Activation.permits_watch(tmp_path)
    assert "remains off" in str(err.value) and "quarry enable" in str(err.value)
    enable_project(tmp_path, client)
    assert Activation.permits_watch(tmp_path)
    assert not disabled.is_regular_file()


@pytest.mark.parametrize("shared", [False, True])
def test_off_survives_registration_refusal_after_fallback_clear(
    tmp_path: Path, *, shared: bool
) -> None:
    client = FakeRegistryClient()
    if shared:
        EnabledMarker(tmp_path, Scope.PROJECT).write()
    PersonalOff(tmp_path).hold()

    def refuse(*_args: object) -> None:
        assert not Activation.permits_watch(tmp_path)
        raise ValueError("registration refused")

    with (
        patch.object(FakeRegistryClient, "register", refuse),
        pytest.raises(ValueError, match="registration refused"),
    ):
        enable_project(tmp_path, client)
    assert not Activation.permits_watch(tmp_path)
    enable_project(tmp_path, client)
    assert Activation.permits_watch(tmp_path)


def test_lost_checkout_marker_during_failed_registration(tmp_path: Path) -> None:
    client = FakeRegistryClient()
    EnabledMarker(tmp_path, Scope.PROJECT).write()
    PersonalOff(tmp_path).hold()
    disabled = Scope.LOCAL.file(tmp_path, "disabled")

    def refuse(*_args: object) -> None:
        assert disabled.remove()
        raise ValueError("registration refused")

    with (
        patch.object(FakeRegistryClient, "register", refuse),
        pytest.raises(ValueError, match="registration refused"),
    ):
        enable_project(tmp_path, client)
    assert not Activation.permits_watch(tmp_path)
    assert PersonalOff.active(tmp_path)
    enable_project(tmp_path, client)
    assert Activation.permits_watch(tmp_path)


def test_cancelled_enable_restores_off_and_preserves_cancellation(
    tmp_path: Path,
) -> None:
    client = FakeRegistryClient()
    EnabledMarker(tmp_path).write()
    PersonalOff(tmp_path).hold()
    cancelled = asyncio.CancelledError("registration cancelled")

    def cancel(*_args: object) -> None:
        assert Scope.LOCAL.file(tmp_path, "disabled").remove()
        raise cancelled

    with (
        patch.object(FakeRegistryClient, "register", cancel),
        pytest.raises(asyncio.CancelledError) as raised,
    ):
        enable_project(tmp_path, client)
    assert raised.value is cancelled
    assert "Quarry off" in cancelled.__notes__[0]
    assert not Activation.permits_watch(tmp_path)
    # An unrelated exception active in the caller is not a registration failure.
    try:
        raise LookupError
    except LookupError:
        enable_project(tmp_path, client)
    assert Activation.permits_watch(tmp_path)


@pytest.mark.parametrize("failure", ["denied", "unchanged", "replaced"])
def test_local_commit_failure_reports_registration_and_preserves_off(
    tmp_path: Path,
    failure: str,
) -> None:
    client = FakeRegistryClient()
    EnabledMarker(tmp_path, Scope.PROJECT).write()
    PersonalOff(tmp_path).hold()
    disabled = Scope.LOCAL.file(tmp_path, "disabled")
    remove = SafeRepoPath.remove

    def refuse_checkout(file: SafeRepoPath) -> bool:
        if file.path == disabled.path:
            if failure == "unchanged":
                return False
            if failure == "replaced":
                file.path.unlink()
                file.path.symlink_to(tmp_path / "other")
                return remove(file)
            raise PermissionError(errno.EACCES, "denied")
        return remove(file)

    with (
        patch.object(SafeRepoPath, "remove", refuse_checkout),
        pytest.raises(OSError) as err,
    ):
        enable_project(tmp_path, client)
    assert "off" in str(err.value) and "quarry enable" in str(err.value)
    assert not Activation.permits_watch(tmp_path)
    if failure == "replaced":
        assert disabled.path.is_symlink()
        disabled.path.unlink()
    else:
        assert disabled.is_regular_file()
    enable_project(tmp_path, client)
    assert len(client.registered) == 1
    assert Activation.permits_watch(tmp_path)


def test_missing_home_keeps_live_denial_and_retries(tmp_path: Path) -> None:
    EnabledMarker(tmp_path, Scope.PROJECT).write()
    client = FakeRegistryClient()
    with (
        patch.object(QuarryHome, "home", side_effect=HomeUnresolvedError("missing")),
        patch.object(SafeRepoPath, "create_exclusive", side_effect=OSError("full")),
        patch("quarry.personal_off.threading.Timer") as timer,
    ):
        with pytest.raises(OSError, match="restart"):
            disable_project(tmp_path, client)
        assert not Activation.permits_watch(tmp_path)
        _, callback, args = timer.call_args.args
    assert callback(*args)
    assert not Activation.permits_watch(tmp_path)
    enable_project(tmp_path, client)
    assert Activation.permits_watch(tmp_path)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_unwritable_fallback_refuses_before_enable_edits(tmp_path: Path) -> None:
    client = FakeRegistryClient()
    PersonalOff(tmp_path).hold()
    saved = QuarryHome.root() / "disabled"
    saved.chmod(0o555)
    try:
        with pytest.raises(OSError, match="remains off"):
            enable_project(tmp_path, client)
        assert not client.registered
        assert not Scope.LOCAL.file(tmp_path, "enabled").is_regular_file()
        assert not Activation.permits_watch(tmp_path)
    finally:
        saved.chmod(0o755)
    enable_project(tmp_path, client)
    assert Activation.permits_watch(tmp_path)
