#!/usr/bin/env bash
[[ -f "$HOME/.punt-hooks-kill" ]] && exit 0
command -v quarry-hook >/dev/null 2>&1 || exit 0
# SessionEnd: capture the session transcript on close.
#
# Claude Code cancels any SessionEnd hook still running when the session tears
# down ("Hook cancelled"), and a large transcript takes ~12s to ingest. The
# harness kills the process, so `|| true` cannot save a slow synchronous run.
# Read stdin here, pass it to a detached job via argv (the harness may close
# fd 0 on exit), and return at once so the ingest outlives the teardown window.
#
# The payload is read one byte at a time, and the read is bounded twice: it ends
# once SECONDS has advanced by 2, and after 1 second without a byte. SECONDS
# counts whole wall-clock seconds, so an advance of 2 takes 1 to 2 real seconds
# (never less, whenever in a second the hook starts), and the last read adds at
# most 1 s: the hook is out of its read in under 3 s however the writer behaves.
# A writer that trickles a byte every few hundred milliseconds resets the idle
# bound each time, so only the first bound stops it. The read ends at once on
# EOF, and a real payload (a few hundred bytes, written whole) is read in well
# under the first bound. The harness can leave its end of the pipe open at
# teardown, and a plain `cat` would then block inside the cancellation window.
# Bytes already read stay in INPUT when the timeout fires (macOS /bin/bash 3.2
# discards a timed-out read's partial input, so a single timed read is not used).
#
# The job leads its own session and process group, so it survives both SIGHUP
# and a teardown kill of the hook's process group. setsid does that where
# present; the macOS base install lacks it but ships perl, whose POSIX::setsid
# is the same call. With neither, nohup survives SIGHUP only.
#
# The job's stderr is appended to session-end-hook.log in quarry's log directory
# (~/.punt-labs/quarry/logs), with a timestamped exit status when it fails:
# quarry-hook can die before its own logging starts (a broken install, an import
# error), and the transcript would otherwise be lost with no trace. The log is
# opened only where that is safe: HOME is an absolute path, and the path is not a
# symlink or anything but a regular file (a FIFO would hang the open, a symlink
# would redirect the write). That check is a snapshot, not a guarantee: a writer
# in the 0700 log directory can still swap the path before the open. The hook
# opens the file once, as fd 3, confirms that fd is a regular file, and gives it
# to the job as its stderr, so no later swap can reach the job's own open. The
# directory and file are created private. Where the log cannot be used the job's
# stderr is discarded and the hook says so on its own stderr, which the harness
# keeps, but only after the job is launched: the harness may have closed that
# stderr by teardown, and the write then raises SIGPIPE, which must not cost the
# payload. The hook still succeeds.
INPUT=""
DEADLINE=$((SECONDS + 2))
while (( SECONDS < DEADLINE )) && IFS= read -r -d "" -n 1 -t 1 CHAR; do INPUT+="$CHAR"; done
LOG_PATH="$HOME/.punt-labs/quarry/logs/session-end-hook.log"
exec 3>/dev/null
if [[ "$HOME" == /* && ! -L "$LOG_PATH" && ( ! -e "$LOG_PATH" || -f "$LOG_PATH" ) ]]; then
  OLD_UMASK=$(umask)
  umask 077
  # `command` keeps a failed open from exiting the shell in POSIX mode.
  mkdir -p "${LOG_PATH%/*}" 2>/dev/null && { command exec 3>>"$LOG_PATH"; } 2>/dev/null
  umask "$OLD_UMASK"
fi
if [[ -f /dev/fd/3 ]]; then
  LOG_OK=1
else
  command exec 3>/dev/null
  LOG_OK=
fi
JOB="printf '%s' \"\$1\" | quarry-hook session-end"
JOB+=" || { rc=\$?; printf '%s quarry-hook session-end exited %s\n'"
JOB+=" \"\$(date -u +%Y-%m-%dT%H:%M:%SZ)\" \"\$rc\" >&2; }"
if command -v setsid >/dev/null 2>&1; then
  setsid bash -c "$JOB" _ "$INPUT" >/dev/null 2>&3 3>&- &
elif command -v perl >/dev/null 2>&1; then
  perl -MPOSIX -e 'POSIX::setsid(); exec @ARGV' bash -c "$JOB" _ "$INPUT" >/dev/null 2>&3 3>&- &
else
  nohup bash -c "$JOB" _ "$INPUT" >/dev/null 2>&3 3>&- &
fi
disown 2>/dev/null || true
exec 3>&-
[[ -n "$LOG_OK" ]] || ( echo "quarry session-end: cannot write $LOG_PATH; job errors are discarded" >&2 ) || true
exit 0
