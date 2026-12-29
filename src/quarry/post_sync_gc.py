"""The garbage collection that follows a table rewrite, and the memory it reports."""

from __future__ import annotations

import gc
import logging
import time
from typing import final

from quarry.process_memory import ProcessMemory

logger = logging.getLogger(__name__)


@final
class PostSyncGc:
    """Collect every generation so a superseded index connection is reclaimed."""

    __slots__ = ()

    def run(self) -> None:
        """Run a full collection and log how long it took and the memory held."""
        t_gc = time.perf_counter()
        gc.collect(2)
        elapsed = time.perf_counter() - t_gc
        logger.info(
            "sync: post-sync GC in %.2fs, %s", elapsed, ProcessMemory().describe()
        )
