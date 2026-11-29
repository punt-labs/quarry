"""Lightweight hook entry point — bypasses full CLI import chain.

The ``quarry`` CLI (``__main__.py``) imports typer, pydantic, lancedb,
onnxruntime, and the full pipeline stack — seconds of module load
before a single line of handler code runs.

This module is the entry point for ``quarry-hook``, which dispatches
directly to handler functions via ``sys.argv``.  Each handler lazily
imports only what it needs, avoiding the full dependency tree — and, since
the capture hook posts to the running daemon, no handler imports the
engine at all.

Import cost: ~0.1s (stdlib only) vs ~1.5s+ (full CLI).
"""

from __future__ import annotations

import sys
from collections.abc import Callable

from quarry._cli_entry import CliEntry
from quarry.hook_dispatch import HookDispatch


def main() -> None:
    """Dispatch hook commands via sys.argv — no typer overhead."""
    args = sys.argv[1:]
    if not args:
        sys.exit("Usage: quarry-hook <event>")

    event = args[0]
    handler = _HANDLERS.get(event)
    if handler is None:
        sys.exit(f"Unknown hook event: {event}")
    CliEntry.run(handler)


# ── Handler dispatch ─────────────────────────────────────────────────


def _session_setup() -> None:
    from quarry._stdlib import handle_session_setup  # noqa: PLC0415

    HookDispatch.run(handle_session_setup, requires_activation=False)


def _session_start() -> None:
    from quarry.hooks import handle_session_start  # noqa: PLC0415

    HookDispatch.run(handle_session_start)


def _post_web_fetch() -> None:
    from quarry.hooks import handle_post_web_fetch  # noqa: PLC0415

    HookDispatch.run(handle_post_web_fetch)


def _pre_compact() -> None:
    from quarry.hooks import handle_pre_compact  # noqa: PLC0415

    HookDispatch.run(handle_pre_compact)


def _session_end() -> None:
    from quarry.hooks_agent import HookAgent  # noqa: PLC0415

    HookDispatch.run(HookAgent.session_end)


def _post_web_search() -> None:
    from quarry.hooks_agent import HookAgent  # noqa: PLC0415

    HookDispatch.run(HookAgent.post_web_search)


def _post_read() -> None:
    from quarry.hooks_agent import HookAgent  # noqa: PLC0415

    HookDispatch.run(HookAgent.post_read)


def _subagent_stop() -> None:
    from quarry.hooks_agent import HookAgent  # noqa: PLC0415

    HookDispatch.run(HookAgent.subagent_stop)


_HANDLERS: dict[str, Callable[[], None]] = {
    "session-setup": _session_setup,
    "session-start": _session_start,
    "post-web-fetch": _post_web_fetch,
    "pre-compact": _pre_compact,
    "session-end": _session_end,
    "post-web-search": _post_web_search,
    "post-read": _post_read,
    "subagent-stop": _subagent_stop,
}


if __name__ == "__main__":
    main()
