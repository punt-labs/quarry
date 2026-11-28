"""Dispatch hook payloads only when their checkout permits background activity."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from quarry._hook_trace import HookPayload, HookTrace, MalformedHookPayloadError
from quarry._stdlib import read_hook_stdin
from quarry.enablement_state import Activation
from quarry.home_paths import HomeUnresolvedError
from quarry.logging_config import LoggingConfig

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)


def run_hook(handler: Callable[[dict[str, object]], dict[str, object]]) -> None:
    """Read stdin JSON, call *handler*, write stdout JSON.  Fail-open.

    Hook diagnostics use the shared durable file, never the JSON stdout stream.
    """
    try:
        payload = HookPayload.parse(read_hook_stdin())
        if not _hook_enabled(payload):
            return
        LoggingConfig.hook()
        reply = json.dumps(handler(payload))
    except (MalformedHookPayloadError, UnicodeDecodeError):
        HookTrace.reject()
        reply = "{}"
    except Exception as exc:
        if isinstance(exc, HomeUnresolvedError):
            raise  # one clean line from the entry point, never a traceback
        logger.error("Hook dispatch failed (fail-open, %s)", type(exc).__name__)
        reply = "{}"
    sys.stdout.write(reply + "\n")


def _hook_enabled(payload: dict[str, object]) -> bool:
    cwd = HookPayload.as_dir(payload.get("cwd"))
    return not cwd or Activation.governing(Path(cwd)).enabled
