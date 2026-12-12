"""Wait out a full ingest queue when a mission round is posted."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, ClassVar, Self, final

from quarry.client import QuarryError
from quarry.run_halt import RunHalt

if TYPE_CHECKING:
    from collections.abc import Callable

    from quarry.api import RememberRequest
    from quarry.client import QuarryClient


@final
class QueueAdmission:
    """Post requests, retrying while the daemon's ingest queue is full.

    A full queue answers 503 and the request is not accepted. Each refused
    request is retried with a doubling delay (:attr:`FIRST_DELAY` up to
    :attr:`MAX_DELAY`) until :attr:`DEADLINE` seconds have passed, then the
    refusal is raised. As in backfill, after :attr:`RunHalt.MAX_FULL` requests
    in a row that outlasted the deadline the queue is not draining: later
    requests get one attempt each and no wait, until one is accepted.
    """

    FIRST_DELAY: ClassVar[float] = 0.5
    MAX_DELAY: ClassVar[float] = 10.0
    DEADLINE: ClassVar[float] = 120.0
    FULL_STATUS: ClassVar[int] = 503

    __slots__ = ("_clock", "_full", "_sleep")

    _clock: Callable[[], float]
    _full: int
    _sleep: Callable[[float], None]

    def __new__(
        cls,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> Self:
        """Start with no refusals; the clock and sleep are injectable for tests."""
        self = super().__new__(cls)
        self._clock = clock
        self._sleep = sleep
        self._full = 0
        return self

    def remember(self, client: QuarryClient, request: RememberRequest) -> None:
        """Post *request*, raising the daemon's refusal if the queue stays full."""
        patient = self._full < RunHalt.MAX_FULL
        deadline = self._clock() + self.DEADLINE
        delay = self.FIRST_DELAY
        while True:
            try:
                client.remember(request)
            except QuarryError as exc:
                if exc.status != self.FULL_STATUS:
                    self._full = 0
                    raise
                if not patient or self._clock() + delay > deadline:
                    self._full += 1
                    raise
                self._sleep(delay)
                delay = min(delay * 2, self.MAX_DELAY)
            else:
                self._full = 0
                return
