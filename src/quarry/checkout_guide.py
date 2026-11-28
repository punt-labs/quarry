"""Deposit and refresh the pinned guide in a checkout's selected scope."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Self, final

from quarry.enablement_state import Scope
from quarry.guidance import Guidance

if TYPE_CHECKING:
    from pathlib import Path

    from quarry.safe_paths import SafeRepoPath

_MANIFEST = ".vendored-manifest"
_INVENTORY = "CLAUDE.md\n"
logger = logging.getLogger(__name__)


@final
class CheckoutGuide:
    """Keep the installed guide pinned until an explicit, ownership-checked refresh."""

    __slots__ = ("_guide", "_manifest")

    _guide: SafeRepoPath
    _manifest: SafeRepoPath

    def __new__(cls, root: Path, scope: Scope = Scope.PROJECT) -> Self:
        """Anchor vendored guidance and its ownership inventory to the checkout."""
        self = super().__new__(cls)
        self._guide = scope.file(root, "CLAUDE.md")
        self._manifest = scope.file(root, _MANIFEST)
        return self

    @property
    def guide_path(self) -> Path:
        """Return the deposited guide's path under the tool subtree."""
        return self._guide.path

    def deposit(self) -> bool:
        """Deposit a fresh guide, leaving an existing copy pinned."""
        created = self._guide.create_exclusive(self._shipped_text(), mode=0o644)
        if created:
            self._manifest.create_exclusive(_INVENTORY, mode=0o644)
        return created

    def refresh(self) -> bool:
        """Replace the pinned guide only after verifying vendored ownership."""
        existing = self._read(self._guide)
        inventory = self._read(self._manifest)
        self._verify_ownership(existing, inventory)
        shipped = self._shipped_text()
        if existing != shipped:
            if existing is not None and inventory is None:
                logger.warning("Replacing legacy vendored guide %s", self._guide.path)
            self._guide.write_atomic(shipped)
        if inventory != _INVENTORY:
            self._manifest.write_atomic(_INVENTORY)
        return existing != shipped

    def _verify_ownership(self, existing: str | None, inventory: str | None) -> None:
        if inventory not in (None, "", _INVENTORY):
            msg = f"unexpected vendored paths in {self._manifest.path}"
            raise ValueError(msg)
        if existing is not None and inventory == "":
            msg = f"{self._guide.path} is not owned by {self._manifest.path}"
            raise ValueError(msg)

    @staticmethod
    def _read(file: SafeRepoPath) -> str | None:
        try:
            return file.read_text()
        except FileNotFoundError:
            return None

    @staticmethod
    def _shipped_text() -> str:
        try:
            return Guidance.shipped_text()
        except (FileNotFoundError, ModuleNotFoundError) as exc:
            msg = (
                f"quarry vendored guide not found: expected {Guidance.source()}. "
                "This is a packaging bug — the wheel must ship the data package."
            )
            raise RuntimeError(msg) from exc
