"""Choose the disable report for shared, overridden, and fully off checkouts."""

from __future__ import annotations

from typing import TYPE_CHECKING, final

from quarry.disable_outcome import DisableOutcome

if TYPE_CHECKING:
    from quarry.enable_contract import DisableResult


@final
class ScopedDisableOutcome:
    """Handle outcomes where scoped teardown leaves a registration in place."""

    __slots__ = ()

    @staticmethod
    def lines(result: DisableResult, *, keep_data: bool) -> list[str]:
        """Explain the remaining activation, or report the full teardown."""
        if result.shared_guide:
            return [
                f"Disabled quarry for this checkout of {result.directory}",
                "  The shared guide still loads; shared permissions remain granted.",
                *result.permissions.lines("Removed quarry permission rules from"),
            ]
        if result.registration_kept:
            return ["Quarry remains enabled by another scope in this checkout."]
        return DisableOutcome.of(result, keep_data=keep_data).lines()
