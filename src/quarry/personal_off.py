"""Keep a personal off decision when the checkout cannot be written."""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from typing import TYPE_CHECKING, ClassVar, Self, final

from quarry.home_paths import HomeUnresolvedError, QuarryHome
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

    __slots__ = ("_root", "_target", "_timer")

    _lock: ClassVar[threading.RLock] = threading.RLock()
    _pending: ClassVar[dict[Path, PersonalOff]] = {}
    _root: Path
    _target: SafeRepoPath | None
    _timer: threading.Timer | None

    def __new__(cls, root: Path) -> Self:
        """Record the canonical checkout even when the home is unavailable."""
        self = super().__new__(cls)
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
        with cls._lock:
            try:
                return root in cls._pending or cls(root)._file.is_regular_file()
            except HomeUnresolvedError:
                return False

    def hold(self) -> str:
        """Apply off before attempting the alternate save and report its status."""
        with self._lock:
            self._cancel()
            self._pending[self._root] = self
            if self._save(1):
                return "Quarry off. Saved a personal override in your Quarry home."
            return (
                "Quarry off in this process only. Retrying while running; other "
                "processes or a restart may use the earlier choice until saved."
            )

    def _save(self, delay: int) -> bool:
        with self._lock:
            if self._pending.get(self._root) is not self:
                return False
            try:
                self._file.write_atomic("", mode=0o600)
            except (OSError, ValueError, HomeUnresolvedError):
                logger.warning("Quarry off: retrying personal save in %ss", delay)
                self._timer = threading.Timer(delay, self._save, (min(60, delay * 2),))
                self._timer.daemon = True
                self._timer.start()
                return False
            del self._pending[self._root]
            logger.info("Quarry off: saved personal override")
            return True

    def validate_clear(self) -> None:
        """Refuse an enable before registration if a saved denial cannot be removed."""
        if self._file.is_regular_file() and not os.access(
            self._file.path.parent, os.W_OK | os.X_OK
        ):
            msg = (
                "Quarry remains off. Restore write access to the disabled directory "
                "in your Quarry home and enable again."
            )
            raise PermissionError(msg)

    def clear(self) -> None:
        """Cancel stale retries only when an explicit local enable commits."""
        with self._lock:
            if self._file.is_regular_file():
                self._file.remove()
            self._cancel()

    def _cancel(self) -> None:
        pending = self._pending.pop(self._root, None)
        if pending is not None and pending._timer is not None:
            pending._timer.cancel()
