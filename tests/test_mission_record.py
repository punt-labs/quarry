"""Behaviour of :class:`quarry.mission_record.MissionRecord`."""

from __future__ import annotations

from quarry.mission_record import MissionRecord
from quarry.mission_records import MissionRound
from tests.mission_fixtures import Rounds


def test_an_open_mission_freezes_only_rounds_below_the_current() -> None:
    record = MissionRecord(
        contract=Rounds.contract(status="open", current_round=2),
        rounds=(MissionRound(1, None, None), MissionRound(2, None, None)),
    )
    assert [r.number for r in record.frozen_rounds()] == [1]


def test_a_closed_mission_freezes_every_round() -> None:
    record = MissionRecord(
        contract=Rounds.contract(status="closed", current_round=2),
        rounds=(MissionRound(1, None, None), MissionRound(2, None, None)),
    )
    assert [r.number for r in record.frozen_rounds()] == [1, 2]
