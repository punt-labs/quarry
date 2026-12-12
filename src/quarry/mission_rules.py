"""The value rules ethos validates on mission files, checked before a filing."""

from __future__ import annotations

import calendar
import re
from collections.abc import Mapping
from typing import final

from quarry.mission_refusal import MissionRefusalError

_RECOMMENDATIONS = frozenset({"continue", "advance", "pivot", "stop", "escalate"})
_VERDICTS = frozenset({"pass", "fail", "escalate"})
# What Go's time.Parse(time.RFC3339, s) accepts (Go 1.26, format.go): ASCII
# digits only, a one- or two-digit hour, a comma or a period before the
# fractional seconds, and a zone of Z or an hh:mm offset. Its range checks are
# applied in _is_rfc3339.
_RFC3339 = re.compile(
    r"\A(?P<y>[0-9]{4})-(?P<mo>[0-9]{2})-(?P<d>[0-9]{2})T"
    r"(?P<h>[0-9]{1,2}):(?P<mi>[0-9]{2}):(?P<s>[0-9]{2})(?:[.,][0-9]+)?"
    r"(?:Z|[-+](?P<oh>[0-9]{2}):(?P<om>[0-9]{2}))\Z"
)
_DAYS = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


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
            raise MissionRefusalError(msg)
        return text

    @staticmethod
    def verdict(text: str, where: str) -> str:
        """Return *text* if it is a verdict ethos accepts (result.go:194)."""
        if text not in _VERDICTS:
            msg = f"{where}: verdict is not one of pass, fail, escalate"
            raise MissionRefusalError(msg)
        return text

    @staticmethod
    def created_at(text: str, where: str) -> str:
        """Return *text* if it parses as RFC 3339 (round_decisions.go:63)."""
        if not EthosRules._is_rfc3339(text):
            msg = f"{where}: created_at is not an RFC 3339 timestamp"
            raise MissionRefusalError(msg)
        return text

    @staticmethod
    def _is_rfc3339(text: str) -> bool:
        """Return whether Go's ``time.Parse(time.RFC3339, text)`` accepts *text*.

        Year 0 is a year, a zone may be up to 24:60 (format.go:1268), and no
        Python ``datetime`` is built, so a year ``datetime`` refuses still counts.
        """
        found = _RFC3339.match(text)
        if found is None:
            return False
        fields = {k: int(v) for k, v in found.groupdict(default="0").items()}
        return EthosRules.day_exists(fields) and EthosRules.clock_in_range(fields)

    @staticmethod
    def day_exists(fields: Mapping[str, int]) -> bool:
        """Return whether the year, month and day name a day Go accepts."""
        month = fields["mo"]
        if not 1 <= month <= 12:
            return False
        longest = _DAYS[month - 1] + (month == 2 and calendar.isleap(fields["y"]))
        return 1 <= fields["d"] <= longest

    @staticmethod
    def clock_in_range(fields: Mapping[str, int]) -> bool:
        """Return whether the clock and the zone are within Go's ranges."""
        return (
            fields["h"] <= 23
            and fields["mi"] <= 59
            and fields["s"] <= 59
            and fields["oh"] <= 24
            and fields["om"] <= 60
        )
