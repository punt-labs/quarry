"""Logic tests for plugin/hooks/session-end.sh using a mock ``quarry-hook``.

SessionEnd runs in Claude Code's teardown window: a hook still running when the
harness exits is cancelled. The hook must therefore return promptly and hand the
slow transcript ingest to a detached job.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK = REPO_ROOT / "plugin" / "hooks" / "session-end.sh"
PARENT_DEADLINE_S = 2.0
JOB_DEADLINE_S = 15.0
# The hook ends its read once SECONDS has advanced by 2, which takes 1 to 2 s of
# wall clock (SECONDS counts whole seconds), or after 1 s without a byte: it is out
# of its read in under 3 s however the writer behaves.  A loaded runner needs slack.
TRICKLE_DEADLINE_S = 4.5
# On macOS the system bash is 3.2, the one a user's hook runs under; a bash 5 first
# on PATH there would hide the bugs the hook works around.
BASH = "/bin/bash" if Path("/bin/bash").exists() else (shutil.which("bash") or "bash")
PAYLOAD = '{"session_id": "abc", "transcript_path": "/tmp/t.jsonl"}'


def _mock_quarry_hook(
    bin_dir: Path, log: Path, delay_s: float, pgid_log: Path | None = None
) -> None:
    script = bin_dir / "quarry-hook"
    pgid_line = f'ps -o pgid= -p $$ > "{pgid_log}"\n' if pgid_log else ""
    script.write_text(
        "#!/bin/sh\n"
        + pgid_line
        + f"sleep {delay_s}\n"
        + f'printf "%s\\n" "$1" >> "{log}"\n'
        + f'cat >> "{log}"\n'
        + f'printf "\\n" >> "{log}"\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)


def _mock_capture_hook(bin_dir: Path, out: Path) -> None:
    """A ``quarry-hook`` that stores its stdin byte for byte, whole or not at all."""
    script = bin_dir / "quarry-hook"
    script.write_text(f'#!/bin/sh\ncat > "{out}.part"\nmv "{out}.part" "{out}"\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)


def _mock_failing_hook(bin_dir: Path) -> None:
    """A ``quarry-hook`` that dies before any logging of its own would start."""
    script = bin_dir / "quarry-hook"
    script.write_text(
        "#!/bin/sh\necho 'ImportError: no module named quarry' >&2\nexit 1\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)


def _tools_without(bin_dir: Path, hidden: set[str]) -> Path:
    """A PATH dir of symlinks to every tool the hook needs except ``hidden``."""
    bin_dir.mkdir()
    for name in (
        "bash",
        "cat",
        "ps",
        "sleep",
        "printf",
        "nohup",
        "perl",
        "env",
        "mv",
        "date",
    ):
        found = BASH if name == "bash" else shutil.which(name)
        if found and name not in hidden:
            (bin_dir / name).symlink_to(found)
    return bin_dir


def _env(home: Path, path_dirs: list[Path], *, system: bool = True) -> dict[str, str]:
    dirs = [str(d) for d in path_dirs]
    if system:
        dirs += ["/usr/bin", "/bin"]
    return {"HOME": str(home), "PATH": os.pathsep.join(dirs)}


def _run_hook(
    home: Path, path_dirs: list[Path], *, system: bool = True
) -> tuple[subprocess.CompletedProcess[str], float]:
    env = _env(home, path_dirs, system=system)
    start = time.monotonic()
    result = subprocess.run(
        [BASH, str(HOOK)],
        input=PAYLOAD,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    return result, time.monotonic() - start


def _wait_for(log: Path) -> str:
    deadline = time.monotonic() + JOB_DEADLINE_S
    while time.monotonic() < deadline:
        if log.exists() and log.read_text().count("\n") >= 2:
            return log.read_text()
        time.sleep(0.1)
    return log.read_text() if log.exists() else ""


class TestSessionEndHook:
    def test_parent_returns_promptly_on_slow_ingest(self, tmp_path: Path) -> None:
        log = tmp_path / "calls.log"
        _mock_quarry_hook(tmp_path, log, delay_s=5)
        result, elapsed = _run_hook(tmp_path, [tmp_path])
        assert result.returncode == 0
        assert elapsed < PARENT_DEADLINE_S

    def test_detached_job_gets_input_and_runs_session_end(self, tmp_path: Path) -> None:
        log = tmp_path / "calls.log"
        _mock_quarry_hook(tmp_path, log, delay_s=1)
        result, _ = _run_hook(tmp_path, [tmp_path])
        assert result.returncode == 0
        lines = _wait_for(log).splitlines()
        assert lines[0] == "session-end"
        assert lines[1] == PAYLOAD

    def test_detached_job_runs_in_its_own_process_group(self, tmp_path: Path) -> None:
        log = tmp_path / "calls.log"
        pgid_log = tmp_path / "pgid.log"
        _mock_quarry_hook(tmp_path, log, delay_s=1, pgid_log=pgid_log)
        parent_pgid = os.getpgid(0)
        result, _ = _run_hook(tmp_path, [tmp_path])
        assert result.returncode == 0
        _wait_for(log)
        job_pgid = int(pgid_log.read_text().strip())
        assert job_pgid != parent_pgid

    def test_perl_fallback_runs_in_its_own_process_group(self, tmp_path: Path) -> None:
        log = tmp_path / "calls.log"
        pgid_log = tmp_path / "pgid.log"
        tools = _tools_without(tmp_path / "tools", {"setsid"})
        _mock_quarry_hook(tmp_path, log, delay_s=1, pgid_log=pgid_log)
        result, _ = _run_hook(tmp_path, [tmp_path, tools], system=False)
        assert result.returncode == 0
        lines = _wait_for(log).splitlines()
        assert lines[1] == PAYLOAD
        assert int(pgid_log.read_text().strip()) != os.getpgid(0)

    def test_open_pipe_does_not_block_parent_and_payload_arrives(
        self, tmp_path: Path
    ) -> None:
        log = tmp_path / "calls.log"
        _mock_quarry_hook(tmp_path, log, delay_s=1)
        proc = subprocess.Popen(
            [BASH, str(HOOK)],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=_env(tmp_path, [tmp_path]),
            text=True,
        )
        assert proc.stdin is not None
        start = time.monotonic()
        proc.stdin.write(PAYLOAD)
        proc.stdin.flush()
        try:
            rc = proc.wait(timeout=PARENT_DEADLINE_S + 1)
        finally:
            elapsed = time.monotonic() - start
            if proc.poll() is None:
                proc.kill()
            proc.stdin.close()
        assert rc == 0
        assert elapsed < PARENT_DEADLINE_S
        lines = _wait_for(log).splitlines()
        assert lines[0] == "session-end"
        assert lines[1] == PAYLOAD

    def test_kill_switch_short_circuits(self, tmp_path: Path) -> None:
        log = tmp_path / "calls.log"
        _mock_quarry_hook(tmp_path, log, delay_s=0)
        (tmp_path / ".punt-hooks-kill").write_text("")
        result, _ = _run_hook(tmp_path, [tmp_path])
        assert result.returncode == 0
        time.sleep(0.5)
        assert not log.exists()

    def test_missing_quarry_hook_exits_zero(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        result, _ = _run_hook(tmp_path, [empty])
        assert result.returncode == 0

    def test_a_writer_that_trickles_bytes_cannot_hold_the_hook(
        self, tmp_path: Path
    ) -> None:
        _mock_quarry_hook(tmp_path, tmp_path / "calls.log", delay_s=0)
        proc = subprocess.Popen(
            [BASH, str(HOOK)],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=_env(tmp_path, [tmp_path]),
        )
        assert proc.stdin is not None
        stdin = proc.stdin
        stop = threading.Event()

        def trickle() -> None:
            # One byte every 0.4 s: inside the 1 s idle timeout every time.
            try:
                while not stop.wait(0.4):
                    stdin.write(b"x")
                    stdin.flush()
            except (BrokenPipeError, ValueError):
                return

        writer = threading.Thread(target=trickle, daemon=True)
        writer.start()
        start = time.monotonic()
        try:
            rc = proc.wait(timeout=TRICKLE_DEADLINE_S + 10)
            elapsed = time.monotonic() - start
        finally:
            stop.set()
            if proc.poll() is None:
                proc.kill()
            writer.join(timeout=2)
            stdin.close()
        assert rc == 0
        assert elapsed < TRICKLE_DEADLINE_S

    def test_a_job_that_dies_leaves_its_stderr_in_the_quarry_log_dir(
        self, tmp_path: Path
    ) -> None:
        _mock_failing_hook(tmp_path)
        result, _ = _run_hook(tmp_path, [tmp_path])
        assert result.returncode == 0
        log = tmp_path / ".punt-labs" / "quarry" / "logs" / "session-end-hook.log"
        deadline = time.monotonic() + JOB_DEADLINE_S
        while time.monotonic() < deadline and "exited 1" not in (
            log.read_text() if log.exists() else ""
        ):
            time.sleep(0.1)
        text = log.read_text()
        assert "ImportError: no module named quarry" in text
        assert "quarry-hook session-end exited 1" in text

    def test_an_unwritable_log_dir_does_not_stop_the_hook_or_the_job(
        self, tmp_path: Path
    ) -> None:
        out = tmp_path / "payload.bin"
        _mock_capture_hook(tmp_path, out)
        (tmp_path / ".punt-labs").write_text("a file where the dir should be")
        result, _ = _run_hook(tmp_path, [tmp_path])
        assert result.returncode == 0
        assert _wait_for_file(out) == PAYLOAD.encode()
        assert CANNOT_WRITE in result.stderr


CANNOT_WRITE = "quarry session-end: cannot write "
LOG_REL = Path(".punt-labs") / "quarry" / "logs" / "session-end-hook.log"


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_a_payload_written_just_after_a_second_boundary_still_arrives(
    tmp_path: Path,
) -> None:
    # bash's SECONDS counts whole wall-clock seconds, so a hook started at x.97 sees
    # it tick 30 ms later: a read bounded by SECONDS alone would stop right there.
    out = tmp_path / "payload.bin"
    _mock_capture_hook(tmp_path, out)
    payload = (PAYLOAD + " ").encode() * 6
    while not 0.96 < time.time() % 1 < 0.975:
        time.sleep(0.001)
    proc = subprocess.Popen(
        [BASH, str(HOOK)],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=_env(tmp_path, [tmp_path]),
    )
    assert proc.stdin is not None
    time.sleep(0.05)
    proc.stdin.write(payload)
    proc.stdin.close()
    assert proc.wait(timeout=10) == 0
    assert _wait_for_file(out) == payload


class TestSessionEndLog:
    def test_a_new_log_is_private(self, tmp_path: Path) -> None:
        _mock_failing_hook(tmp_path)
        result, _ = _run_hook(tmp_path, [tmp_path])
        assert result.returncode == 0
        log = tmp_path / LOG_REL
        assert _mode(log) == 0o600
        assert [_mode(d) for d in (log.parent, log.parent.parent)] == [0o700, 0o700]

    def test_each_failure_line_carries_a_utc_timestamp(self, tmp_path: Path) -> None:
        _mock_failing_hook(tmp_path)
        _run_hook(tmp_path, [tmp_path])
        log = tmp_path / LOG_REL
        deadline = time.monotonic() + JOB_DEADLINE_S
        while time.monotonic() < deadline and "exited" not in (
            log.read_text() if log.exists() else ""
        ):
            time.sleep(0.1)
        pattern = r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ quarry-hook session-end exited 1$"
        assert re.search(pattern, log.read_text(), re.MULTILINE)

    def test_a_fifo_at_the_log_path_does_not_hang_the_hook(
        self, tmp_path: Path
    ) -> None:
        out = tmp_path / "payload.bin"
        _mock_capture_hook(tmp_path, out)
        log = tmp_path / LOG_REL
        log.parent.mkdir(parents=True)
        os.mkfifo(log)
        result, elapsed = _run_hook(tmp_path, [tmp_path])
        assert result.returncode == 0
        assert elapsed < PARENT_DEADLINE_S
        assert CANNOT_WRITE in result.stderr
        assert _wait_for_file(out) == PAYLOAD.encode()

    def test_a_symlink_at_the_log_path_is_not_followed(self, tmp_path: Path) -> None:
        _mock_failing_hook(tmp_path)
        target = tmp_path / "target.txt"
        target.write_text("keep")
        log = tmp_path / LOG_REL
        log.parent.mkdir(parents=True)
        log.symlink_to(target)
        result, _ = _run_hook(tmp_path, [tmp_path])
        assert result.returncode == 0
        assert CANNOT_WRITE in result.stderr
        time.sleep(1.0)  # the job has failed by now; it must not have written
        assert target.read_text() == "keep"

    def test_a_relative_home_writes_nothing_and_says_so(self, tmp_path: Path) -> None:
        _mock_failing_hook(tmp_path)
        env = _env(tmp_path, [tmp_path])
        env["HOME"] = "relhome"
        result = subprocess.run(
            [BASH, str(HOOK)],
            input=PAYLOAD,
            capture_output=True,
            text=True,
            env=env,
            cwd=tmp_path,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0
        assert CANNOT_WRITE in result.stderr
        time.sleep(1.0)
        assert not (tmp_path / "relhome").exists()


HOSTILE_PAYLOADS = {
    "embedded newline": b"a\nb",
    "trailing newlines": b"a\n\n",
    "leading newline": b"\na",
    "backslashes": b"a\\nb\\\\ \\",
    "surrounding whitespace": b"  \t a b \t ",
    "multibyte": "caf\u00e9 \u65e5\u672c".encode(),
    "four-byte emoji": "ok \U0001f600 done".encode(),
    "dash n": b"-n",
    "shell syntax": b"$(touch X) `id` $HOME '\"",
}


def _wait_for_file(path: Path) -> bytes:
    deadline = time.monotonic() + JOB_DEADLINE_S
    while time.monotonic() < deadline:
        if path.exists():
            return path.read_bytes()
        time.sleep(0.1)
    return b""


@pytest.mark.parametrize("payload", HOSTILE_PAYLOADS.values(), ids=HOSTILE_PAYLOADS)
def test_the_payload_arrives_byte_for_byte_and_is_never_executed(
    tmp_path: Path, payload: bytes
) -> None:
    out = tmp_path / "payload.bin"
    marker = tmp_path / "X"
    _mock_capture_hook(tmp_path, out)
    result = subprocess.run(
        [BASH, str(HOOK)],
        input=payload,
        capture_output=True,
        env=_env(tmp_path, [tmp_path]),
        cwd=tmp_path,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0
    assert _wait_for_file(out) == payload
    assert not marker.exists()


class TestSessionEndWithStderrClosed:
    """The harness may have closed its end of the hook's stderr by teardown."""

    @staticmethod
    def _run_with_dead_stderr(
        home: Path, env_home: str | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        read_end, write_end = os.pipe()
        os.close(read_end)  # a write to this pipe now raises SIGPIPE
        env = _env(home, [home])
        if env_home is not None:
            env["HOME"] = env_home
        try:
            return subprocess.run(
                [BASH, str(HOOK)],
                input=PAYLOAD.encode(),
                stdout=subprocess.DEVNULL,
                stderr=write_end,
                env=env,
                cwd=home,
                timeout=30,
                check=False,
            )
        finally:
            os.close(write_end)

    def test_an_unusable_log_does_not_cost_the_payload(self, tmp_path: Path) -> None:
        out = tmp_path / "payload.bin"
        _mock_capture_hook(tmp_path, out)
        log = tmp_path / LOG_REL
        log.parent.mkdir(parents=True)
        os.mkfifo(log)
        result = self._run_with_dead_stderr(tmp_path)
        assert result.returncode == 0
        assert _wait_for_file(out) == PAYLOAD.encode()

    def test_a_relative_home_does_not_cost_the_payload(self, tmp_path: Path) -> None:
        out = tmp_path / "payload.bin"
        _mock_capture_hook(tmp_path, out)
        result = self._run_with_dead_stderr(tmp_path, env_home="relhome")
        assert result.returncode == 0
        assert _wait_for_file(out) == PAYLOAD.encode()


def test_a_log_that_cannot_be_opened_does_not_cost_the_payload_in_posix_mode(
    tmp_path: Path,
) -> None:
    # In POSIX mode a failed redirection on the special builtin `exec` exits the shell.
    out = tmp_path / "payload.bin"
    _mock_capture_hook(tmp_path, out)
    log = tmp_path / LOG_REL
    log.parent.mkdir(parents=True)
    log.touch(mode=0o000)
    env = _env(tmp_path, [tmp_path])
    env["POSIXLY_CORRECT"] = "1"
    result = subprocess.run(
        [BASH, str(HOOK)],
        input=PAYLOAD.encode(),
        capture_output=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0
    assert _wait_for_file(out) == PAYLOAD.encode()
    assert CANNOT_WRITE.encode() in result.stderr
