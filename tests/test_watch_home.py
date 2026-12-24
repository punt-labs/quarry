"""Watch admission during an outage of the personal override store."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch

from quarry.daemon.watch_roots import WatchRoots
from quarry.enablement_state import EnabledMarker
from quarry.home_paths import HomeUnresolvedError, QuarryHome

if TYPE_CHECKING:
    from pathlib import Path


def test_unresolved_home_does_not_walk_checkout_on_each_retry(tmp_path: Path) -> None:
    EnabledMarker(tmp_path).write()
    with (
        patch.object(
            QuarryHome, "home", side_effect=HomeUnresolvedError("unavailable")
        ),
        patch.object(WatchRoots, "_enabled_descendants", return_value=()) as walk,
    ):
        assert WatchRoots.plan(tmp_path, automatic=True) is None
        walk.assert_not_called()
    assert WatchRoots.plan(tmp_path, automatic=True) is not None
