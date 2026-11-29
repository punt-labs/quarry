"""Every hook entry point fails open: an exception never reaches Claude Code.

A hook that raised would interrupt the session. Each ``quarry-hook`` entry point
runs its handler through :meth:`quarry.hook_dispatch.HookDispatch.run`, which
logs failures and writes an empty response. The test makes each handler raise
and asserts the entry point still answers ``{}`` and does not raise.
"""

from __future__ import annotations

import io
import logging
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from quarry import _hook_entry
from quarry._stdlib import HookConfig
from quarry.pre_compact_hook import PreCompactHook


def _raiser(_payload: dict[str, object]) -> dict[str, object]:
    msg = "handler fault"
    raise RuntimeError(msg)


_TARGETS = {
    "session-setup": "quarry._stdlib.handle_session_setup",
    "session-start": "quarry.hooks.handle_session_start",
    "post-web-fetch": "quarry.hooks.handle_post_web_fetch",
    "pre-compact": "quarry.hooks.handle_pre_compact",
    "session-end": "quarry.hooks_agent.HookAgent.session_end",
    "post-web-search": "quarry.hooks_agent.HookAgent.post_web_search",
    "post-read": "quarry.hooks_agent.HookAgent.post_read",
    "subagent-stop": "quarry.hooks_agent.HookAgent.subagent_stop",
}


def test_the_table_covers_every_entry_point() -> None:
    assert set(_TARGETS) == set(_hook_entry._HANDLERS)  # pyright: ignore[reportPrivateUsage]


def test_off_checkout_still_runs_session_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(sys, "stdin", io.StringIO(f'{{"cwd": "{tmp_path}"}}'))
    monkeypatch.setattr(sys, "argv", ["quarry-hook", "session-setup"])
    with (
        patch("quarry.hook_dispatch.LoggingConfig.hook"),
        patch(_TARGETS["session-setup"], return_value={}) as deploy_commands,
    ):
        _hook_entry.main()
    deploy_commands.assert_called_once_with({"cwd": str(tmp_path)})


@pytest.mark.parametrize("event", sorted(set(_TARGETS) - {"session-setup"}))
def test_off_checkout_answers_an_empty_object_without_running_the_handler(
    event: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An off checkout does nothing, yet still answers Claude Code with JSON."""
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(sys, "stdin", io.StringIO(f'{{"cwd": "{tmp_path}"}}'))
    with (
        patch("quarry.hook_dispatch.LoggingConfig.hook"),
        patch(_TARGETS[event], return_value={"ran": True}) as handler,
    ):
        _hook_entry._HANDLERS[event]()  # pyright: ignore[reportPrivateUsage]
    handler.assert_not_called()
    assert capsys.readouterr().out.strip() == "{}"


@pytest.mark.parametrize("event", sorted(_TARGETS))
def test_a_raising_handler_answers_an_empty_object_and_does_not_raise(
    event: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    target = _TARGETS[event]
    replacement = staticmethod(_raiser) if ".HookAgent." in target else _raiser
    with (
        patch("quarry.hook_dispatch.LoggingConfig.hook"),
        patch(target, new=replacement),
    ):
        _hook_entry._HANDLERS[event]()  # pyright: ignore[reportPrivateUsage]
    assert capsys.readouterr().out.strip() == "{}"
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.ERROR


def test_an_unserializable_reply_answers_an_empty_object(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    with (
        patch("quarry.hook_dispatch.LoggingConfig.hook"),
        patch(_TARGETS["session-start"], new=lambda _payload: {"x": object()}),
    ):
        _hook_entry._HANDLERS["session-start"]()  # pyright: ignore[reportPrivateUsage]
    assert capsys.readouterr().out == "{}\n"
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.ERROR


@pytest.mark.parametrize("event", sorted(_TARGETS))
@pytest.mark.parametrize("raw", ["PRIVATE_BAD_JSON", "[]", "null", "", "{}"])
def test_malformed_payload_is_one_private_warning(
    event: str,
    raw: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    if event == "session-setup" and raw in {"{}", ""}:
        pytest.skip("Setup uses environment, not payload fields")
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    monkeypatch.setattr(sys, "argv", ["quarry-hook", event])
    with patch("quarry.hook_dispatch.LoggingConfig.hook"):
        _hook_entry.main()
    assert capsys.readouterr().out == "{}\n"
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.name == "quarry.hooks"
    assert record.levelno == logging.WARNING
    assert record.getMessage() == "malformed_payload"
    assert record.exc_info is None
    assert record.exc_text is None
    assert "PRIVATE_BAD_JSON" not in caplog.text
    assert "Error" not in caplog.text


def test_disabled_compaction_is_not_malformed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    with patch(
        "quarry.pre_compact_hook.load_hook_config",
        return_value=HookConfig(compaction=False),
    ):
        assert (
            PreCompactHook(
                {
                    "cwd": str(tmp_path),
                    "transcript_path": "/session.jsonl",
                    "session_id": "s",
                }
            ).run()
            == {}
        )
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.INFO
    assert "skip:config" in caplog.text


def test_invalid_utf8_is_one_private_warning(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "r") as stdin, os.fdopen(write_fd, "wb") as writer:
        writer.write(b"PRIVATE_BYTES\xff")
        writer.close()
        monkeypatch.setattr(sys, "stdin", stdin)
        monkeypatch.setattr(sys, "argv", ["quarry-hook", "session-start"])
        with patch("quarry.hook_dispatch.LoggingConfig.hook"):
            _hook_entry.main()
    assert capsys.readouterr().out == "{}\n"
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.name == "quarry.hooks"
    assert record.levelno == logging.WARNING
    assert record.getMessage() == "malformed_payload"
    assert record.exc_info is None
    assert record.exc_text is None
