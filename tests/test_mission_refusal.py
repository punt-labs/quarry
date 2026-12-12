"""Behaviour of :class:`quarry.mission_refusal.MissionRefusalError`."""

from __future__ import annotations

from quarry.failure_reason import FailureReason
from quarry.mission_refusal import MissionRefusalError


def test_its_message_reaches_a_failure_line() -> None:
    line = FailureReason.line("m", MissionRefusalError("results.yaml: bad"))
    assert line == "m: results.yaml: bad"


def test_it_is_a_value_error() -> None:
    assert issubclass(MissionRefusalError, ValueError)
