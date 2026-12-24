"""Keep a personal off decision when the checkout cannot be written."""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from typing import TYPE_CHECKING, ClassVar, Self, final

from quarry.activation_reason import Reason
from quarry.failure_reason import FailureReason
from quarry.home_paths import HomeUnresolvedError, QuarryHome
from quarry.redacted_failure import RedactedFailure
from quarry.safe_paths import SafeRepoPath

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)


@final
class PersonalOff:
    """Save only a denial, never grants, registry actions or checkout edits.

    The private marker lets separate hooks and the daemon observe off even
    when a checkout is read-only. If both stores fail, keep the denial in
    memory and retry only the private save while this process is alive.
    """

    __slots__ = ("_failure", "_root", "_target", "_timer")

    _lock: ClassVar[threading.RLock] = threading.RLock()
    _pending: ClassVar[dict[Path, PersonalOff]] = {}
    _unavailable: ClassVar[bool] = False
    _failures: ClassVar[int] = 0
    _failure: str
    _root: Path
    _target: SafeRepoPath | None
    _timer: threading.Timer | None

    def __new__(cls, root: Path) -> Self:
        """Record the canonical checkout even when the home is unavailable."""
        self = super().__new__(cls)
        self._failure = ""
        self._root = root
        self._target = None
        self._timer = None
        return self

    @property
    def _file(self) -> SafeRepoPath:
        if self._target is None:
            name = hashlib.sha256(os.fsencode(self._root)).hexdigest()
            self._target = SafeRepoPath(
                QuarryHome.home(), (".punt-labs", "quarry", "disabled", name)
            )
        return self._target

    @classmethod
    def active(cls, root: Path) -> bool:
        """Check both the live denial and the durable fallback marker."""
        return cls.reason(root, required=True) is not None

    @classmethod
    def reason(cls, root: Path, *, required: bool) -> Reason | None:
        """Pause an explicit opt-in if the overriding personal choice is unknown."""
        with cls._lock:
            if root in cls._pending:
                return Reason.PERSONAL_FALLBACK
            return cls(root)._read(required=required)

    def _read(self, *, required: bool) -> Reason | None:
        try:
            present = self._file.marker_present()
        except (HomeUnresolvedError, OSError, ValueError) as exc:
            if not required:
                # No enable marker here. Keep looking for the governing checkout
                # without turning standalone document trees into disabled repos.
                return None
            return self._pause(exc)
        return self._available(present=present)

    @classmethod
    def _available(cls, *, present: bool) -> Reason | None:
        if cls._unavailable:
            cls._unavailable = False
            logger.info("Quarry: personal override checks available again")
        return Reason.PERSONAL_FALLBACK if present else None

    @classmethod
    def _pause(cls, exc: Exception) -> Reason:
        cls._failures += 1
        if not cls._unavailable:
            cls._unavailable = True
            logger.warning(
                "Quarry paused checkout automation: personal override unavailable "
                "(%s). Check HOME and read access to your Quarry home. The choice "
                "will be checked again automatically.",
                FailureReason.os_name(exc),
            )
        return Reason.PERSONAL_UNAVAILABLE

    @classmethod
    def failed_checks(cls) -> int:
        """Let each watcher notice skipped opt-ins without storing checkout paths."""
        with cls._lock:
            return cls._failures

    def hold(self) -> str:
        """Apply off before attempting the alternate save and report its status."""
        with self._lock:
            self._cancel()
            self._pending[self._root] = self
            if self._save(1):
                return "Quarry off. Saved a personal override in your Quarry home."
            return (
                f"Quarry off in this process only. {self._failure} Retrying while "
                "running; other processes or a restart may use the earlier choice "
                "until saved."
            )

    def _save(self, delay: int) -> bool:
        with self._lock:
            if self._pending.get(self._root) is not self:
                return False
            try:
                self._file.write_atomic("", mode=0o600)
            except (OSError, ValueError, HomeUnresolvedError) as exc:
                self._failure = self._diagnostic(exc)
                logger.warning(
                    "Quarry off: %s Retrying personal save in %ss",
                    self._failure,
                    delay,
                    exc_info=RedactedFailure.of(exc),
                )
                self._timer = threading.Timer(delay, self._save, (min(60, delay * 2),))
                self._timer.daemon = True
                self._timer.start()
                return False
            del self._pending[self._root]
            logger.info("Quarry off: saved personal override")
            return True

    @staticmethod
    def _diagnostic(exc: Exception) -> str:
        reason = FailureReason.os_name(exc)
        remedy = {
            "ENOSPC": "Free space in your Quarry home.",
            "EDQUOT": "Free space or increase your disk quota.",
            "HomeUnresolvedError": "Set HOME to your absolute home directory.",
            "ValueError": "Check your Quarry home for unsafe paths or symlinks.",
        }.get(reason, "Check write access to your Quarry home.")
        return f"Personal save failed ({reason}). {remedy}"

    def validate_clear(self) -> None:
        """Refuse an enable before registration if a saved denial cannot be removed."""
        try:
            clearable = self._can_clear()
        except (OSError, ValueError) as exc:
            msg = (
                "Quarry remains off. Check HOME and read access to your Quarry home, "
                "then run `quarry enable` again."
            )
            raise PermissionError(msg) from exc
        if not clearable:
            msg = (
                "Quarry remains off. Restore write access to the disabled directory "
                "in your Quarry home and run `quarry enable` again."
            )
            raise PermissionError(msg)

    def _can_clear(self) -> bool:
        return not self._file.marker_present() or os.access(
            self._file.path.parent, os.W_OK | os.X_OK
        )

    def prepare_enable(self, disabled: SafeRepoPath) -> None:
        """Keep off in the checkout until registration and activation both succeed.

        The caller has verified the checkout path. Persist the local denial before
        unlinking the private one, so even a crash in between leaves Quarry off.
        """
        with self._lock:
            if not self.active(self._root):
                return
            try:
                disabled.create_exclusive("", mode=0o644)
                self.clear()
            except (OSError, ValueError, HomeUnresolvedError) as exc:
                msg = (
                    f"Quarry remains off ({FailureReason.os_name(exc)}). Check write "
                    "access to the checkout and your Quarry home, then run "
                    "`quarry enable` again."
                )
                raise OSError(msg) from exc

    def retain(self, disabled: SafeRepoPath) -> str:
        """Restore off after failed registration or an unconfirmed marker removal."""
        if disabled.is_regular_file():
            return "Quarry remains off."
        # A missing or replaced marker no longer protects a shared checkout.
        # Reinstate the private denial without modifying the replacement.
        return self.hold()

    def finish_enable(self, disabled: SafeRepoPath) -> None:
        """Commit a registered checkout or retain off if the marker changed."""
        try:
            self._remove_expected(disabled)
        except (OSError, ValueError) as exc:
            state = self.retain(disabled)
            msg = (
                f"Registration succeeded. {state} Check the local disabled marker "
                "and its permissions, then run `quarry enable` again."
            )
            raise OSError(msg) from exc

    def clear(self) -> None:
        """Retire the private denial and cancel pending saves."""
        with self._lock:
            if self._file.marker_present():
                self._remove_expected(self._file)
            self._cancel()

    @staticmethod
    def _remove_expected(marker: SafeRepoPath) -> None:
        """Require positive confirmation when lifting either personal denial."""
        if not marker.remove():
            msg = "The personal override changed during removal."
            raise OSError(msg)

    def _cancel(self) -> None:
        pending = self._pending.pop(self._root, None)
        if pending is not None and pending._timer is not None:
            pending._timer.cancel()
