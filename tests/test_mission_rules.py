"""Behaviour of :class:`quarry.mission_rules.EthosRules`."""

from __future__ import annotations

import pytest

from quarry.mission_rules import EthosRules


class TestCreatedAtMatchesGoTimeParse:
    """``time.Parse(time.RFC3339, s)`` in Go 1.26 decides what is a timestamp."""

    @pytest.mark.parametrize(
        "stamp",
        [
            "2026-09-09T05:50:07Z",
            "2026-09-09T05:50:07+05:30",
            "2026-09-09T05:50:07.123456789Z",
            "0000-01-01T00:00:00Z",
            "0000-02-29T00:00:00Z",
            "2026-01-02T03:04:05,123Z",
            "2026-01-02T3:04:05Z",
            "2026-01-02T03:04:05+24:00",
            "2026-01-02T03:04:05-00:60",
        ],
    )
    def test_what_go_accepts_is_accepted(self, stamp: str) -> None:
        assert EthosRules.created_at(stamp, "f") == stamp

    @pytest.mark.parametrize(
        "stamp",
        [
            "2026-٠٩-09T05:50:07Z",
            "2026-09-09t05:50:07Z",
            "2026-09-09 05:50:07Z",
            "2026-09-09T05:50:07",
            "2026-02-29T00:00:00Z",
            "0001-02-29T00:00:00Z",
            "2026-09-09T24:00:00Z",
            "2026-09-09T05:60:00Z",
            "2026-09-09T05:50:60Z",
            "2026-09-09T05:50:07+25:00",
            "2026-09-09T05:50:07+00:61",
            "2026-09-09T05:50:07.Z",
            "2026-09-09T05:5:07Z",
            "2026-9-09T05:50:07Z",
        ],
    )
    def test_what_go_refuses_is_refused_without_the_value(self, stamp: str) -> None:
        with pytest.raises(ValueError, match="created_at is not an RFC 3339") as raised:
            EthosRules.created_at(stamp, "f")
        assert stamp not in str(raised.value)
