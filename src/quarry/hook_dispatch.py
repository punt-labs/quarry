"""Dispatch hook payloads only when their checkout permits background activity."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING, final

from quarry._hook_trace import HookPayload, HookTrace, MalformedHookPayloadError
from quarry._stdlib import read_hook_stdin
from quarry.enablement_state import Activation
from quarry.home_paths import HomeUnresolvedError
from quarry.logging_config import LoggingConfig

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)


@final
class HookDispatch:
    """Read and dispatch a hook payload without interrupting the session."""

    @staticmethod
    def run(
        handler: Callable[[dict[str, object]], dict[str, object]],
        *,
        requires_activation: bool = True,
    ) -> None:
        """Read stdin JSON, call the handler, then write stdout JSON. Fail-open.

        Every path writes one JSON object: an off checkout, a rejected payload
        and a failed handler all answer ``{}``.
        """
        reply = "{}"
        try:
            payload = HookPayload.parse(read_hook_stdin())
            if not requires_activation or HookDispatch._enabled(payload):
                LoggingConfig.hook()
                reply = json.dumps(handler(payload))
        except (MalformedHookPayloadError, UnicodeDecodeError):
            HookTrace.reject()
        except Exception as exc:
            if isinstance(exc, HomeUnresolvedError):
                raise  # one clean line from the entry point, never a traceback
            logger.error("Hook dispatch failed (fail-open, %s)", type(exc).__name__)
        sys.stdout.write(reply + "\n")

    @staticmethod
    def _enabled(payload: dict[str, object]) -> bool:
        cwd = HookPayload.as_dir(payload.get("cwd"))
        return not cwd or Activation.governing(Path(cwd)).enabled
