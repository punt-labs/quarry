"""Combine daemon reports with the checkout's local activation decision."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Self, final

from quarry.enablement_state import Activation
from quarry.reports import InsightsReport, StatusReport

if TYPE_CHECKING:
    from quarry.api.meta import StatusResponse

__all__ = ["CheckoutStatus", "InsightsReport"]


@final
class CheckoutStatus:
    """Present daemon status alongside the marker and reason governing cwd."""

    __slots__ = ("_data", "_enablement")

    _data: StatusResponse
    _enablement: str

    def __new__(cls, data: StatusResponse) -> Self:
        """Read the current effective marker once for both output formats."""
        self = super().__new__(cls)
        self._data = data
        self._enablement = Activation.governing(Path.cwd()).describe()
        return self

    def json_data(self) -> dict[str, object]:
        """Add the same effective-state message to the structured response."""
        return {**self._data.model_dump(), "enablement": self._enablement}

    def render(self) -> str:
        """Render the database and checkout status together."""
        return f"{StatusReport(self._data.model_dump()).render()}\n{self._enablement}"
