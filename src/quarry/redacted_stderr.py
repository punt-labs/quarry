"""Redact what ``logging`` writes to stderr when no durable log could be opened."""

from __future__ import annotations

import logging
import sys
from typing import final

from punt_observe.logging import LogRedactor


@final
class RedactedStderr(logging.Formatter):
    """Format a record, then remove credentials and home paths from it."""

    def format(self, record: logging.LogRecord) -> str:
        """Return the formatted record with its secrets removed."""
        return LogRedactor.settle(super().format(record)) or "log record withheld"

    @classmethod
    def install(cls) -> None:
        """Make the handler of last resort redact its warnings."""
        handler = logging.StreamHandler(sys.stderr)
        handler.setLevel(logging.WARNING)
        handler.setFormatter(cls("%(levelname)s %(name)s: %(message)s"))
        logging.lastResort = handler
