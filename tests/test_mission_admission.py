"""Behaviour of :class:`quarry.mission_admission.QueueAdmission`."""

from __future__ import annotations

from typing import Self, final

import pytest

from quarry.api import RememberRequest
from quarry.client import QuarryError
from quarry.mission_admission import QueueAdmission
from quarry.run_halt import RunHalt

_FULL = QuarryError.from_response(503, {"error": "ingest queue full"})
_REQUEST = RememberRequest(name="n", content="c", collection="c")


@final
class _Client:
    """A client whose remember raises each scripted error, then accepts."""

    __slots__ = ("calls", "script")

    calls: int
    script: list[QuarryError]

    def __new__(cls, *script: QuarryError) -> Self:
        self = super().__new__(cls)
        self.calls = 0
        self.script = list(script)
        return self

    def remember(self, request: RememberRequest) -> None:
        self.calls += 1
        if self.script:
            raise self.script.pop(0)


@final
class _Time:
    __slots__ = ("delays", "now")

    delays: list[float]
    now: float

    def __new__(cls) -> Self:
        self = super().__new__(cls)
        self.delays = []
        self.now = 0.0
        return self

    def sleep(self, seconds: float) -> None:
        self.delays.append(seconds)
        self.now += seconds

    def admission(self) -> QueueAdmission:
        return QueueAdmission(clock=lambda: self.now, sleep=self.sleep)


def _forever() -> _Client:
    return _Client(*([_FULL] * 1000))


class TestBackoff:
    def test_the_delay_doubles_from_half_a_second_to_a_cap(self) -> None:
        time = _Time()
        time.admission().remember(_Client(*([_FULL] * 7)), _REQUEST)  # type: ignore[arg-type]
        assert time.delays == [0.5, 1.0, 2.0, 4.0, 8.0, 10.0, 10.0]

    def test_an_accepted_request_never_sleeps(self) -> None:
        time = _Time()
        time.admission().remember(_Client(), _REQUEST)  # type: ignore[arg-type]
        assert time.delays == []

    def test_the_refusal_is_raised_once_the_deadline_would_pass(self) -> None:
        time = _Time()
        client = _forever()
        with pytest.raises(QuarryError) as caught:
            time.admission().remember(client, _REQUEST)  # type: ignore[arg-type]
        assert caught.value.status == 503
        assert time.now <= QueueAdmission.DEADLINE

    def test_another_error_is_raised_at_once(self) -> None:
        time = _Time()
        boom = QuarryError.from_response(500, {"error": "boom"})
        with pytest.raises(QuarryError):
            time.admission().remember(_Client(boom), _REQUEST)  # type: ignore[arg-type]
        assert time.delays == []


class TestQueueThatStaysFull:
    def test_after_a_few_rounds_in_a_row_requests_stop_waiting(self) -> None:
        time = _Time()
        admission = time.admission()
        for _ in range(RunHalt.MAX_FULL):
            with pytest.raises(QuarryError):
                admission.remember(_forever(), _REQUEST)  # type: ignore[arg-type]
        waited = time.now
        client = _forever()
        with pytest.raises(QuarryError):
            admission.remember(client, _REQUEST)  # type: ignore[arg-type]
        assert (client.calls, time.now) == (1, waited)

    def test_an_accepted_request_makes_the_next_one_patient_again(self) -> None:
        time = _Time()
        admission = time.admission()
        for _ in range(RunHalt.MAX_FULL):
            with pytest.raises(QuarryError):
                admission.remember(_forever(), _REQUEST)  # type: ignore[arg-type]
        admission.remember(_Client(), _REQUEST)  # type: ignore[arg-type]
        before = time.now
        admission.remember(_Client(_FULL), _REQUEST)  # type: ignore[arg-type]
        assert time.now == before + QueueAdmission.FIRST_DELAY
