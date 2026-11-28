"""Register the quarry MCP server with Claude Code through ``claude mcp add``."""

from __future__ import annotations

import shutil
import subprocess
from typing import TYPE_CHECKING, Self, final

from quarry.claude_call import ClaudeCall
from quarry.doctor_failure import CheckFailure
from quarry.mcp_constants import MCP_SERVER_NAME as _MCP_SERVER_NAME
from quarry.results import CheckResult

if TYPE_CHECKING:
    from collections.abc import Callable

_SCOPE_USER = ("--scope", "user")


@final
class ClaudeMcpRegistration:
    """The ``--no-plugin`` path: write the quarry server into Claude Code's config.

    When the plugin is registered it declares the server itself, and an entry
    written here would only shadow it (tool-enable-disable.md §2.6/§2.8);
    :meth:`~quarry.doctor_mcp.ClaudeCodeMcp.configure` therefore calls this
    only when the plugin is absent.
    """

    __slots__ = ()

    def __new__(cls) -> Self:
        """Create the registration step; it holds no state."""
        return super().__new__(cls)

    def configure(self) -> CheckResult:
        """Register the quarry server at user scope; never raise.

        Registers at ``--scope user`` (Claude Code's machine-wide scope) rather
        than the ``local`` default, which is scoped to whatever directory
        ``quarry install``/``doctor`` happened to run from. Quarry is a
        once-per-machine install, so its MCP entry must not depend on cwd.

        Add-first, remove-only-if-blocked: try ``claude mcp add`` and act on the
        result. A fresh slot succeeds outright. Only when the add reports the entry
        already exists (e.g. the retired mcp-proxy shim shadowing the direct entry)
        do we remove and re-add — so a failing add on a fresh install never leaves
        Claude Code with no quarry entry. If the re-add fails after a removal, that
        is surfaced loudly (the user must re-run), never reported as configured.

        Always returns a result: a ``claude`` that cannot be run or does not answer
        within the timeout is a failed check, not an exception.
        """
        claude_path = shutil.which("claude")
        if claude_path is None:
            return self._failure("claude CLI not found on PATH")
        try:
            return self._register(claude_path)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return self._failure(
                f"claude could not be run ({CheckFailure.detail(exc)})"
            )

    def _register(self, claude_path: str) -> CheckResult:
        """Add the quarry server; fall through to replace a stale blocking entry."""
        run = ClaudeCall.starting_now(claude_path).run
        add_argv = [
            "mcp",
            "add",
            _MCP_SERVER_NAME,
            *_SCOPE_USER,
            "--",
            *self._command(),
        ]
        result = run(*add_argv)
        if result.returncode == 0:
            return self._configured_ok()
        if "already exists" not in result.stderr:
            return self._failure(f"claude mcp add failed: {self._said(result)}")
        # An entry already exists and blocks the direct add. Remove it and re-add;
        # only now — with the entry confirmed present — do we risk a removal.
        return self._replace_stale_entry(run, add_argv)

    def _replace_stale_entry(
        self, run: Callable[..., subprocess.CompletedProcess[str]], add_argv: list[str]
    ) -> CheckResult:
        """Remove the entry blocking the add, then re-add; surface either failure."""
        try:
            remove = run("mcp", "remove", _MCP_SERVER_NAME, *_SCOPE_USER)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return self._failure(
                "the remove of the stale quarry MCP entry did not finish "
                f"({CheckFailure.detail(exc)}), so the entry may be gone: "
                "re-run 'quarry install' or "
                "'claude mcp add quarry --scope user -- quarry mcp'."
            )
        if remove.returncode != 0:
            # The remove failed: the stale entry is likely still present, so do NOT
            # re-add blindly or claim a removal that did not happen.
            return self._failure(
                "a stale quarry MCP entry blocks the add but could not be removed: "
                f"{self._said(remove)}. Inspect with 'claude mcp list' — a stale "
                "'local'-scope entry can shadow the 'user'-scope one and cause this "
                "exact failure; try 'claude mcp remove quarry --scope local' first, "
                "then re-run 'quarry install'."
            )
        try:
            retry = run(*add_argv)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return self._failure(self._readd_failed(CheckFailure.detail(exc)))
        if retry.returncode == 0:
            return self._configured_ok()
        return self._failure(self._readd_failed(self._said(retry)))

    @staticmethod
    def _configured_ok() -> CheckResult:
        """Return the passing result for a successful user-scope add."""
        return CheckResult(
            name="Claude Code MCP", passed=True, message="configured (scope: user)"
        )

    @staticmethod
    def _readd_failed(why: str) -> str:
        """Say, loudly, that the stale entry is gone and the new one is not in."""
        return (
            f"removed the stale quarry MCP entry but the re-add failed: {why}. "
            "Re-run 'quarry install' or "
            "'claude mcp add quarry --scope user -- quarry mcp'."
        )

    @staticmethod
    def _said(result: subprocess.CompletedProcess[str]) -> str:
        """Return what ``claude`` said (stderr, else stdout) as one bounded line."""
        return CheckFailure.cause(result.stderr) or CheckFailure.cause(result.stdout)

    @staticmethod
    def _command() -> list[str]:
        """Return the command that runs the quarry MCP server directly.

        ``quarry mcp`` is a stdio FastMCP client of the daemon, which it reaches
        through ``QuarryClient``: no shim and no ``sh -c`` wrapper.  Remote access
        is carried by the client's own TLS + pinned-CA login config.
        """
        return ["quarry", "mcp"]

    @staticmethod
    def _failure(message: str) -> CheckResult:
        """Return a non-required, failed ``Claude Code MCP`` CheckResult."""
        return CheckResult(
            name="Claude Code MCP", passed=False, message=message, required=False
        )
