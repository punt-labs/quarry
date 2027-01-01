"""Refuse a private path under home that is reached through a symlink.

punt-observe will not write such a path. Quarry's own readers and reports apply
the same rule, so they cannot answer from a store that is no longer written.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, final

from quarry.home_paths import QuarryHome

if TYPE_CHECKING:
    from pathlib import Path


class LinkedPathError(OSError):
    """A private path is a symlink, or lies below one."""


@final
class PrivatePath:
    """Check the components of a private path below the home directory."""

    __slots__ = ()

    @staticmethod
    def refuse_links(path: Path) -> None:
        """Raise :class:`LinkedPathError` naming the first symlink below home."""
        current = QuarryHome.home()
        if not path.is_relative_to(current):
            return
        for part in path.relative_to(current).parts:
            current /= part
            if current.is_symlink():
                msg = f"{current} is a symlink; use a real file or directory there"
                raise LinkedPathError(msg)
