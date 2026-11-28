"""Rescan many collections while finalizing each database exactly once.

A finalize compacts one database's chunks table and rebuilds its whole FTS
index — every collection's rows, in one pass.  Submitting one per collection
therefore repeats identical table-wide work: six registered collections meant
six back-to-back optimize+rebuild pairs on every safety scan, which is what the
daemon's log showed.  The right granularity is the DATABASE, which is what
:class:`~quarry.daemon.finalize_pacing.FinalizeThrottle` already assumes for
the churn path; this applies it to the sweeps.

The finalize is submitted IMMEDIATELY rather than throttled.  Every sweep is
one-shot or the backstop — the initial watch scan, an explicit ``quarry sync``,
the periodic reconcile — so its finalize is never coalesced away.  Whether it
rewrites the table is decided when it runs: only a table that changed since its
last successful finalize is rewritten, so a scan that found nothing costs no
table-wide work.  Deduplication and rate-limiting are different mechanisms with
different consequences: one drops repeated work, the other defers needed work.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, NamedTuple, final

if TYPE_CHECKING:
    from pathlib import Path

    from quarry.daemon.route_key import RouteKey
    from quarry.daemon.task_state import TaskState
    from quarry.daemon.watch_submit import WatchSubmitter


@final
@dataclass(slots=True)
class ScanSweep:
    """Accumulate per-collection scans, then finalize each database once.

    Built by :meth:`~quarry.daemon.watch_submit.WatchSubmitter.sweep`.  A sweep
    is single-use: :meth:`finish` submits the deferred finalizes and reports
    every task state the sweep produced.
    """

    class Request(NamedTuple):
        """A bulk scan's root and whether it must honor activation."""

        root: Path
        automatic: bool

    _submitter: WatchSubmitter
    automatic: bool
    _states: list[TaskState] = field(init=False, default_factory=list)
    _databases: dict[str, RouteKey] = field(init=False, default_factory=dict)

    @property
    def collections(self) -> int:
        """Return how many collections this sweep scanned."""
        return len(self._states)

    def add(self, key: RouteKey, root: Path) -> None:
        """Submit *key*'s bulk rescan now and mark its database for finalizing.

        The first collection seen for a database owns that database's finalize.
        The finalize is table-wide, so which collection's routing key carries it
        does not affect what it does — only which FIFO it queues behind.
        """
        request = self.Request(root, self.automatic)
        self._states.append(self._submitter.submit_scan_job(key, request))
        self._databases.setdefault(key.database, key)

    def finish(self) -> list[TaskState]:
        """Submit one finalize per database touched; return every task state.

        Each finalize decides when it runs, behind the scans queued ahead of it,
        whether the table changed and so needs a rewrite.  One that rewrites
        stamps the throttle's interval clock and leaves a trailing finalize
        already armed for that database in place; one that skips leaves the
        throttle alone.
        """
        finalizes = list(
            map(self._submitter.submit_finalize_job, self._databases.values())
        )
        self._databases.clear()
        return [*self._states, *finalizes]
