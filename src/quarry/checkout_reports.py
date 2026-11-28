"""Combine daemon reports with the checkout's local activation decision."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Self, final

from quarry.enablement_state import Activation
from quarry.reports import InsightsReport, StatusReport

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Any

__all__ = ["CheckoutStatus", "InsightsReport"]


@final
class CheckoutStatus:
    """Present daemon status alongside the marker and reason governing cwd."""

    __slots__ = ("_data", "_enablement")

    _data: Mapping[str, Any]
    _enablement: str

    def __new__(cls, data: Mapping[str, Any]) -> Self:
        """Read the current effective marker once for both output formats."""
        self = super().__new__(cls)
        self._data = data
        self._enablement = Activation.governing(Path.cwd()).describe()
        return self

    def json_data(self) -> dict[str, Any]:
        """Add the same effective-state message to the structured response."""
        return {**self._data, "enablement": self._enablement}

    def render(self) -> str:
        """Render the database and checkout status together."""
        return f"{StatusReport(self._data).render()}\n{self._enablement}"
