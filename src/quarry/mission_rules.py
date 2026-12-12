"""The value rules ethos validates on mission files, checked before a filing."""

from __future__ import annotations

import datetime
import re
from typing import final

_RECOMMENDATIONS = frozenset({"continue", "advance", "pivot", "stop", "escalate"})
_VERDICTS = frozenset({"pass", "fail", "escalate"})
# Go's time.RFC3339 layout: a capital T, two-digit fields, and Z or an offset.
_RFC3339 = re.compile(
    r"^(?P<y>\d{4})-(?P<mo>\d{2})-(?P<d>\d{2})T"
    r"(?P<h>\d{2}):(?P<mi>\d{2}):(?P<s>\d{2})(?:\.\d+)?"
    r"(?:Z|[-+](?P<oh>\d{2}):(?P<om>\d{2}))$"
)


@final
class EthosRules:
    """What ethos accepts in a field. Each check raises ``ValueError``.

    A message names the field and the rule, never the value: it may be
    private prose.
    """

    __slots__ = ()

    @staticmethod
    def recommendation(text: str, where: str) -> str:
        """Return *text* if it is a recommendation ethos accepts (reflection.go:150)."""
        if text not in _RECOMMENDATIONS:
            msg = f"{where}: recommendation is not one of the five ethos accepts"
            raise ValueError(msg)
        return text

    @staticmethod
    def verdict(text: str, where: str) -> str:
        """Return *text* if it is a verdict ethos accepts (result.go:194)."""
        if text not in _VERDICTS:
            msg = f"{where}: verdict is not one of pass, fail, escalate"
            raise ValueError(msg)
        return text

    @staticmethod
    def created_at(text: str, where: str) -> str:
        """Return *text* if it parses as RFC 3339 (round_decisions.go:63)."""
        if not EthosRules._is_rfc3339(text):
            msg = f"{where}: created_at is not an RFC 3339 timestamp"
            raise ValueError(msg)
        return text

    @staticmethod
    def _is_rfc3339(text: str) -> bool:
        """Return whether *text* is a moment that exists, in Go's RFC 3339 layout."""
        found = _RFC3339.match(text)
        if found is None:
            return False
        fields = {k: int(v) for k, v in found.groupdict(default="0").items()}
        try:
            datetime.datetime(
                fields["y"],
                fields["mo"],
                fields["d"],
                fields["h"],
                fields["mi"],
                fields["s"],
            )
        except ValueError:
            return False
        return fields["oh"] <= 23 and fields["om"] <= 59
