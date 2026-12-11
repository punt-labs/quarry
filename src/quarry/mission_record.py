"""A parsed mission: its contract and every numbered round, read together."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, final

if TYPE_CHECKING:
    from quarry.mission_records import MissionContract, MissionRound


@final
@dataclass(frozen=True, slots=True)
class MissionRecord:
    """A parsed mission directory: its contract and every numbered round."""

    contract: MissionContract
    rounds: tuple[MissionRound, ...]

    def frozen_rounds(self) -> tuple[MissionRound, ...]:
        """Return the rounds ethos can no longer append to."""
        return tuple(r for r in self.rounds if r.is_frozen(self.contract))
