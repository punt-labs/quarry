"""Dispatch the activation-aware scan requested by session startup."""

from __future__ import annotations

from typing import final

from quarry._cli_entry import CliEntry
from quarry.api import API_VERSION
from quarry.client import HttpxTransport, TargetResolver


@final
class BackgroundScan:
    """Use the ordinary daemon target without falling back to a manual sync."""

    @staticmethod
    def dispatch() -> None:
        """Request the activation-aware sweep using standard transport settings."""
        CliEntry.run(BackgroundScan._request)

    @staticmethod
    def _request() -> None:
        config = TargetResolver.resolve()
        transport = HttpxTransport.from_mapping(config.remote_mapping())
        transport.request("POST", f"/v{API_VERSION}/sync/automatic", json_body={})
