"""Repair failed subscriptions independently of periodic content scans."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Self, final

from quarry.daemon.watch_paths import WatchPaths
from quarry.personal_off import PersonalOff
from quarry.redacted_failure import RedactedFailure

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from quarry.daemon.route_key import RouteKey
    from quarry.daemon.watch_reconcile import ReconcilerDeps

logger = logging.getLogger("quarry.daemon.watch_loop")


@dataclass(frozen=True, slots=True)
class RetryDelay:
    """Double the interval between attempts without limiting their number."""

    due: float = 0.0
    delay: float = 1.0

    def failed(self, now: float) -> RetryDelay:
        """Schedule the next attempt from the end of this one."""
        delay = min(60.0, self.delay * 2)
        return RetryDelay(now + delay, delay)


@final
class WatchRecovery:
    """Supervise independent watch checks and safety scans under one lifetime."""

    __slots__ = ("_deps", "_failed_checks", "_retries", "_startup")

    _deps: ReconcilerDeps
    _failed_checks: int
    _retries: dict[RouteKey, RetryDelay]
    _startup: RetryDelay | None

    def __new__(cls, deps: ReconcilerDeps) -> Self:
        """Bind recovery to one daemon run."""
        self = super().__new__(cls)
        self._deps = deps
        self._failed_checks = PersonalOff.failed_checks()
        self._retries = {}
        self._startup = None
        return self

    async def start(self) -> None:
        """Retry incomplete discovery without repeating successful scans."""
        self._failed_checks = PersonalOff.failed_checks()
        complete = await WatchPaths.start(self._deps.roster, self._deps.begin, logger)
        if complete and self._failed_checks == PersonalOff.failed_checks():
            self._startup = None
        else:
            retry = self._startup or RetryDelay(delay=0.5)
            self._startup = retry.failed(asyncio.get_running_loop().time())

    async def run(self, scan: Callable[[], Awaitable[bool]]) -> None:
        """Check handles every second, even when periodic scans are disabled."""
        interval = self._deps.ctx.settings.watch_safety_scan_s
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self._periodic("health check", 1.0, self.check))
            if interval > 0:
                tasks.create_task(self._periodic("safety reconcile", interval, scan))

    @staticmethod
    async def _periodic(
        name: str, interval: float, action: Callable[[], Awaitable[bool]]
    ) -> None:
        clock = asyncio.get_running_loop().time
        retry = RetryDelay(clock() + interval, 0.5)
        while True:
            await asyncio.sleep(max(0.0, retry.due - clock()))
            try:
                complete = await action()
            except Exception as exc:
                complete = False
                logger.error("watch: %s failed", name, exc_info=RedactedFailure.of(exc))
            if complete:
                retry = RetryDelay(clock() + interval, 0.5)
            else:
                retry = retry.failed(clock())
                logger.warning("watch: retrying %s in %ss", name, retry.delay)

    async def check(self) -> bool:
        """Check each subscription independently; never retry a removed key."""
        if self._discovery_due():
            await self.start()
        roster = self._deps.roster
        keys = roster.keys()
        for removed in self._retries.keys() - set(keys):
            del self._retries[removed]
        for key in keys:
            await self._check_key(key)
        return True

    def _discovery_due(self) -> bool:
        """Rediscover registrations paused by an outage, including mid-run losses."""
        if self._startup is not None:
            return asyncio.get_running_loop().time() >= self._startup.due
        return self._failed_checks != PersonalOff.failed_checks()

    async def _check_key(self, key: RouteKey) -> None:
        clock = asyncio.get_running_loop().time
        retry = self._retries.get(key)
        try:
            if not await self._due(key, retry):
                return
            await self._repair(key)
            if self._deps.roster.watch_handle_alive(key) is not False:
                self._retries.pop(key, None)
                return
        except Exception as exc:
            logger.error("watch: repair failed", exc_info=RedactedFailure.of(exc))
        retry = (retry or RetryDelay()).failed(clock())
        self._retries[key] = retry
        logger.warning("watch: degraded subscription; retry in %ss", retry.delay)

    async def _due(self, key: RouteKey, retry: RetryDelay | None) -> bool:
        """Honor a disable even while a failed watch is backing off."""
        roster = self._deps.roster
        roots = roster.roots(key)
        if roots is None:
            self._retries.pop(key, None)
            return False
        if not await asyncio.to_thread(roots.authorized):
            return roster.roots(key) is roots
        if roster.watch_handle_alive(key) is not False:
            self._retries.pop(key, None)
            return False
        return retry is None or retry.due <= asyncio.get_running_loop().time()

    async def _repair(self, key: RouteKey) -> None:
        roster = self._deps.roster
        previous = roster.roots(key)
        if previous is None:
            return
        # Re-read activation, scratch policy and registration membership. A
        # deregister or replacement during discovery supersedes this attempt.
        plan = await WatchPaths.plan_current(roster, key, previous.directory, logger)
        if roster.roots(key) is not previous:
            return
        if plan is None or not plan.authorized():
            self._deps.teardown(key)
        elif plan != previous:
            self._deps.begin(key, plan)
        elif roster.repair(key):
            logger.info("watch: tree restored; scanning for missed events")
            self._deps.submitter.submit_scan(key, plan.directory)
