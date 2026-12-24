"""Personal disable when the normal checkout marker cannot be saved."""

from __future__ import annotations

import errno
import os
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
