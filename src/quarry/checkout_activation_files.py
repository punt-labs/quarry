"""Resolve the scope-specific files edited by an enablement transaction."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self, final

from quarry.checkout_guide import CheckoutGuide
from quarry.claude_import import ClaudeMdImport
from quarry.enablement_state import EnabledMarker, Scope
from quarry.gitignore import QuarryGitignore

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


@final
class CheckoutActivationFiles:
    """Select the guide, import host, marker, and ignore policy for a scope."""

    __slots__ = (
        "_before_marker",
        "_gitignore",
        "_guide",
        "_host",
        "_line",
        "_marker",
        "_refresh",
    )

    _before_marker: Callable[[], None] | None
    _gitignore: QuarryGitignore | None
    _guide: CheckoutGuide
    _host: ClaudeMdImport
    _line: str
    _marker: EnabledMarker
    _refresh: bool

    def __new__(
        cls,
        root: Path,
        scope: Scope = Scope.PROJECT,
        *,
        refresh: bool = False,
        before_marker: Callable[[], None] | None = None,
    ) -> Self:
        """Bind operations to one checkout with a pinned or refreshed guide."""
        self = super().__new__(cls)
        self._guide = CheckoutGuide(root, scope)
        self._host = ClaudeMdImport(root / scope.host)
        self._marker = EnabledMarker(root, scope)
        self._line = scope.guide_import
        self._gitignore = QuarryGitignore(root) if scope is Scope.PROJECT else None
        self._refresh = refresh
        self._before_marker = before_marker
        return self

    @property
    def host(self) -> Path:
        """Return the import host whose lock serializes edits."""
        return self._host.path

    def exclude_captures(self) -> bool:
        """Apply shared exclusions only when they belong to this scope."""
        return self._gitignore is not None and self._gitignore.ensure()

    def deposit_guide(self) -> bool:
        """Write a new guide, or explicitly refresh the pinned version."""
        return self._guide.refresh() if self._refresh else self._guide.deposit()

    def register_import(self) -> bool:
        """Register the guide import in the selected host."""
        return self._host.register(self._line)

    def prune_import(self) -> bool:
        """Remove the guide import from the selected host."""
        return self._host.prune(self._line)

    def marker_present(self) -> bool:
        """Return whether this scope has an enabled marker."""
        return self._marker.is_present()

    def write_marker(self) -> bool:
        """Commit this scope's activation."""
        if self._before_marker is not None:
            self._marker.validate()
            self._before_marker()
        return self._marker.write()

    def remove_marker(self) -> bool:
        """Remove the marker, treating a refused path as absent."""
        try:
            return self._marker.remove()
        except ValueError:
            return False
