"""The refusal a mission file's content earns: a reason that names no value."""

from __future__ import annotations

from quarry.refusal import RefusalError


class MissionRefusalError(RefusalError):
    """A mission file holds something ethos or quarry will not read.

    The message names the file, the field and the rule, never the value: a
    mission file carries private prose, and the message reaches the scan's
    error line and its log.
    """
