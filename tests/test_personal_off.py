"""Personal disable when the normal checkout marker cannot be saved."""

from __future__ import annotations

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
