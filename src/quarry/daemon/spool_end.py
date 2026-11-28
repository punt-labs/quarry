"""Read how a job's spool ended: while the abort waited, or after it stopped."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Self, final

from quarry.daemon.abort_reason import Aborted, AbortReason

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Callable

    from quarry.daemon.queued_unit import QueuedUnit
    from quarry.daemon.spool_discard import SpoolDiscard

logger = logging.getLogger(__name__)


@final
class SpoolEnd:
    """A job's spool that has ended, and what it came to.

    The spool's future is read here and nowhere else, so every way it can end is
    named exactly once: a failure is logged by the job's kind and collection with
    its frames redacted, a cancel is logged, and a write that succeeded is the
    job's outcome or, for a job that stored meanwhile, a record to remove.
    """

    __slots__ = ("_item", "_spooling")

    _item: QueuedUnit
    _spooling: asyncio.Future[Aborted]

    def __new__(cls, item: QueuedUnit, spooling: asyncio.Future[Aborted]) -> Self:
        """Bind the job to the spool future that ended late."""
        self = super().__new__(cls)
        self._item = item
        self._spooling = spooling
        return self

    @classmethod
    def on_done(
        cls, item: QueuedUnit, handler: Callable[[Self], None]
    ) -> Callable[[asyncio.Future[Aborted]], None]:
        """Return a done callback that hands *item*'s ended spool to *handler*."""
        return lambda spooling: handler(cls(item, spooling))

    @property
    def item(self) -> QueuedUnit:
        """Return the job whose spool ended."""
        return self._item

    def for_waiter(self) -> Aborted:
        """Return the outcome of a spool that ended while the abort waited.

        A failed write is logged and is the job's loss; a cancelled spool raises
        :class:`asyncio.CancelledError`, which its caller treats as unfinished.
        """
        if (failure := self._spooling.exception()) is not None:
            self._item.log_failure("spooling", failure)
            return AbortReason.NOT_WRITTEN
        return self._spooling.result()

    def for_stored(self, discard: SpoolDiscard) -> None:
        """Remove what the spool wrote for a job that stored; log one that did not end.

        Nothing needs recovering, but nothing else reads a failed or cancelled
        spool, so each gets its one line.
        """
        if not self._log_unusable():
            discard.discard_late(self._spooling)

    def for_unfinished(self) -> Aborted | None:  # None: cancelled, still unfinished
        """Return the outcome that corrects an unfinished job, logging how it ended.

        A cancelled spool leaves the job unfinished, because its thread may still
        write.
        """
        if self._log_unusable():
            return None if self._spooling.cancelled() else AbortReason.NOT_WRITTEN
        logger.info(
            "abort: a %s job for %s finished spooling after the abort wait",
            type(self._item.job).__name__,
            self._item.job.collection,
        )
        return self._spooling.result()

    def _log_unusable(self) -> bool:
        """Log a late spool that was cancelled or failed; return whether it was.

        A cancel does not stop the daemon thread: its record may still be written,
        and replayed after a restart, storing the content twice.
        """
        if self._spooling.cancelled():
            self._item.log_cancelled("a late spool (may still be written, replayed) of")
        elif failure := self._spooling.exception():
            self._item.log_failure("a late spool of", failure)
        else:
            return False
        return True
