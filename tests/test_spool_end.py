"""SpoolEnd: how a job's ended spool is read, logged and turned into an outcome."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, final

import pytest

from quarry.daemon.abort_reason import Aborted, AbortReason
from quarry.daemon.abort_tally import AbortTerm
from quarry.daemon.daemon_threads import DaemonThreads
from quarry.daemon.queued_unit import QueuedUnit
from quarry.daemon.spool_discard import SpoolDiscard
from quarry.daemon.spool_end import SpoolEnd
from quarry.daemon.task_state import TaskState

if TYPE_CHECKING:
    from pathlib import Path

    from quarry.daemon.context import DaemonContext
    from quarry.daemon.job_spool import SpoolRecord


@final
@dataclass(frozen=True, slots=True)
class _Unit:
    collection: str = "notes"

    async def run(self, ctx: DaemonContext, state: TaskState) -> None:
        del ctx, state

    def spool_record(self) -> SpoolRecord | None:
        return None


def _item() -> QueuedUnit:
    return QueuedUnit(_Unit(), TaskState(task_id="t", kind="remember"))


def _future() -> asyncio.Future[Aborted]:
    return asyncio.get_running_loop().create_future()


async def test_a_failed_spool_corrects_an_unfinished_job_as_not_written_and_logs_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    spooling = _future()
    spooling.set_exception(OSError("secret disk detail"))

    with caplog.at_level(logging.ERROR, logger="quarry.daemon"):
        outcome = SpoolEnd(_item(), spooling).for_unfinished()

    assert outcome is AbortReason.NOT_WRITTEN
    assert "a late spool of a _Unit job for notes (task t) failed" in caplog.text
    assert "secret disk detail" not in caplog.text


async def test_a_cancelled_spool_leaves_an_unfinished_job_unfinished(
    caplog: pytest.LogCaptureFixture,
) -> None:
    spooling = _future()
    spooling.cancel()

    with caplog.at_level(logging.WARNING, logger="quarry.daemon"):
        outcome = SpoolEnd(_item(), spooling).for_unfinished()

    assert outcome is None
    assert (
        "a late spool (may still be written, replayed) of "
        "a _Unit job for notes (task t) was cancelled" in caplog.text
    )


async def test_a_written_spool_is_the_unfinished_jobs_outcome(
    caplog: pytest.LogCaptureFixture,
) -> None:
    spooling = _future()
    written = Aborted("spooled", AbortTerm.SPOOLED)
    spooling.set_result(written)

    with caplog.at_level(logging.INFO, logger="quarry.daemon"):
        outcome = SpoolEnd(_item(), spooling).for_unfinished()

    assert outcome is written
    assert "_Unit job for notes finished spooling after the abort wait" in caplog.text


async def test_a_failed_spool_of_a_job_that_stored_is_logged_once_and_removes_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    record = tmp_path / "remember-1.json"
    record.write_text("{}")
    spooling = _future()
    spooling.set_exception(OSError("secret disk detail"))

    with caplog.at_level(logging.ERROR, logger="quarry.daemon"):
        SpoolEnd(_item(), spooling).for_stored(SpoolDiscard(DaemonThreads(1, "t")))
        await asyncio.sleep(0.05)

    assert caplog.text.count("a late spool of a _Unit job for notes (task t)") == 1
    assert "secret disk detail" not in caplog.text
    assert record.exists()


async def test_a_written_spool_of_a_job_that_stored_has_its_record_removed(
    tmp_path: Path,
) -> None:
    record = tmp_path / "remember-2.json"
    record.write_text("{}")
    spooling = _future()
    spooling.set_result(Aborted("spooled", AbortTerm.SPOOLED, record))

    SpoolEnd(_item(), spooling).for_stored(SpoolDiscard(DaemonThreads(1, "t")))
    for _ in range(200):
        if not record.exists():
            break
        await asyncio.sleep(0.01)

    assert not record.exists()


async def test_a_spool_that_ended_in_the_wait_is_its_outcome_or_a_logged_loss(
    caplog: pytest.LogCaptureFixture,
) -> None:
    written = _future()
    outcome = Aborted("spooled", AbortTerm.SPOOLED)
    written.set_result(outcome)
    failed = _future()
    failed.set_exception(OSError("secret disk detail"))

    with caplog.at_level(logging.ERROR, logger="quarry.daemon"):
        kept = SpoolEnd(_item(), written).for_waiter()
        lost = SpoolEnd(_item(), failed).for_waiter()

    assert kept is outcome
    assert lost is AbortReason.NOT_WRITTEN
    assert "abort: spooling a _Unit job for notes (task t) failed" in caplog.text
    assert "secret disk detail" not in caplog.text


async def test_a_cancelled_spool_raises_cancelled_for_the_waiter() -> None:
    spooling = _future()
    spooling.cancel()

    with pytest.raises(asyncio.CancelledError):
        SpoolEnd(_item(), spooling).for_waiter()


async def test_a_cancelled_spool_of_a_job_that_stored_is_logged_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    spooling = _future()
    spooling.cancel()

    with caplog.at_level(logging.WARNING, logger="quarry.daemon"):
        SpoolEnd(_item(), spooling).for_stored(SpoolDiscard(DaemonThreads(1, "t")))

    lines = [r for r in caplog.records if "was cancelled" in r.getMessage()]
    assert len(lines) == 1
    assert "a _Unit job for notes (task t)" in lines[0].getMessage()
    assert "may still be written" in lines[0].getMessage()
