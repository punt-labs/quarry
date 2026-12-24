"""Name what decided whether Quarry is on in a checkout."""

from __future__ import annotations

from enum import StrEnum


class Reason(StrEnum):
    """The marker, or its absence, behind an effective activation."""

    PROJECT_OPT_OUT = "project opt-out"
    PERSONAL_OVERRIDE = "personal override"
    PERSONAL_FALLBACK = "personal override after checkout save failure"
    PERSONAL_UNAVAILABLE = "personal override unavailable; check HOME and permissions"
    PROJECT_ENABLED = "project enabled"
    PERSONAL_ENABLED = "personal enabled"
    NO_MARKER = "no enabled marker"

    @property
    def is_personal(self) -> bool:
        """Return whether the marker lives in the personal tree, not the shared one."""
        return self in (Reason.PERSONAL_OVERRIDE, Reason.PERSONAL_ENABLED)
