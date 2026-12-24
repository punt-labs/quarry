"""Resolve Quarry's project and personal activation markers."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Self, final

from quarry.activation_reason import Reason
from quarry.git_marker import GitMarker
from quarry.personal_off import PersonalOff
from quarry.safe_paths import SafeRepoPath

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


class Scope(StrEnum):
    """The Claude Code settings scope changed by an enablement operation."""

    LOCAL = "local"
    PROJECT = "project"

    @property
    def tree(self) -> tuple[str, ...]:
        """Return the scoped directory relative to the checkout."""
        if self is Scope.LOCAL:
            return (".punt-labs", "local", "quarry")
        return (".punt-labs", "quarry")

    @property
    def host(self) -> str:
        """Return the scoped Claude guidance host."""
        return "CLAUDE.local.md" if self is Scope.LOCAL else "CLAUDE.md"

    @property
    def guide_import(self) -> str:
        """Return the canonical scoped guide import."""
        return "@" + "/".join((*self.tree, "CLAUDE.md"))

    @property
    def settings(self) -> str:
        """Return the scoped Claude settings filename."""
        return "settings.local.json" if self is Scope.LOCAL else "settings.json"

    def file(self, root: Path, name: str) -> SafeRepoPath:
        """Anchor an activation file under this scope's tree."""
        return SafeRepoPath(root, (*self.tree, name))


@dataclass(frozen=True, slots=True)
class Activation:
    """The effective runtime decision and the file that determined it."""

    enabled: bool
    reason: Reason
    path: Path

    @classmethod
    def governing(cls, directory: Path) -> Activation:
        """Find the closest decision inside the current checkout."""
        directory = directory.resolve()
        opt_out = cls.opt_out(directory)
        if opt_out is not None:
            return cls(enabled=False, reason=Reason.PROJECT_OPT_OUT, path=opt_out)
        for root in (directory, *directory.parents):
            result = cls.at(root)
            if result.decided or GitMarker(root).is_repository():
                return result
        return cls.at(directory)

    @staticmethod
    def opt_out(directory: Path) -> Path | None:
        """Find an opt-out in the owning checkout without crossing a Git root."""
        for root in GitMarker.checkout_roots(directory):
            marker = Scope.PROJECT.file(root, "opt-out")
            if marker.is_regular_file():
                return marker.path
        return None

    @classmethod
    def enabled_roots(cls, trail: tuple[Path, ...]) -> Iterator[Path]:
        """Yield enabled roots up to the first override or checkout boundary."""
        if trail and cls.opt_out(trail[0]) is not None:
            return
        for directory in trail:
            state = cls.at(directory)
            if state.enabled:
                yield directory
            elif state.decided:
                return
            if GitMarker(directory).is_repository():
                return

    @property
    def decided(self) -> bool:
        """Return whether a marker spoke, so the walk upward may stop here."""
        return self.reason is not Reason.NO_MARKER

    def describe(self) -> str:
        """Report whether background behavior is on and what decided it."""
        return f"Quarry {'on' if self.enabled else 'off'}: {self.reason} ({self.path})"

    @property
    def root(self) -> Path:
        """Return the project directory to which the marker belongs."""
        if self.reason in (Reason.PERSONAL_FALLBACK, Reason.PERSONAL_UNAVAILABLE):
            return self.path
        scope = Scope.LOCAL if self.reason.is_personal else Scope.PROJECT
        return self.path.parents[len(scope.tree)]

    @property
    def dormant_checkout(self) -> bool:
        """Distinguish an off repo from a standalone MCP session."""
        return not self.enabled and (
            self.decided
            or GitMarker(self.root).is_present()
            or any(
                scope.file(self.root, "CLAUDE.md").is_regular_file() for scope in Scope
            )
        )

    @classmethod
    def permits_watch(cls, directory: Path) -> bool:
        """Gate automatic watching of checkouts, not standalone document trees."""
        return not cls.governing(directory).dormant_checkout

    @classmethod
    def at(cls, root: Path) -> Activation:
        """Apply opt-out and personal disable before either enable marker."""
        decision = cls._checkout(root)
        if decision.decided and not decision.enabled:
            return decision
        reason = PersonalOff.reason(root, required=decision.enabled)
        return (
            decision if reason is None else cls(enabled=False, reason=reason, path=root)
        )

    @classmethod
    def _checkout(cls, root: Path) -> Activation:
        """Resolve the local files before consulting the private override store."""
        for scope, name, enabled, reason in (
            (Scope.PROJECT, "opt-out", False, Reason.PROJECT_OPT_OUT),
            (Scope.LOCAL, "disabled", False, Reason.PERSONAL_OVERRIDE),
            (Scope.PROJECT, "enabled", True, Reason.PROJECT_ENABLED),
            (Scope.LOCAL, "enabled", True, Reason.PERSONAL_ENABLED),
        ):
            marker = scope.file(root, name)
            if marker.is_regular_file():
                return cls(enabled, reason, marker.path)
        return cls(
            enabled=False,
            reason=Reason.NO_MARKER,
            path=Scope.PROJECT.file(root, "enabled").path,
        )


@final
class EnabledMarker:
    """The presence marker for quarry being enabled in a repo.

    quarry is enabled in a repo when ``<repo>/.punt-labs/quarry/enabled``
    exists (tool-enable-disable.md § 2.7). ``enable`` writes it; ``disable``
    deletes it. This is a distinct signal from directory presence — the
    vendored guide persists after ``disable`` (the dormant state, § 2.9), so
    directory presence cannot mean "enabled." Hook gates and ``punt repo audit``
    both read this file. Per § 2.11 the marker is a commit point:
    :class:`quarry.enablement.Enablement` writes it only after the repo
    ``@.punt-labs/quarry/CLAUDE.md`` import is effective, so marker present ⇒
    import present. The reverse can differ mid-operation (import written, marker
    not) — the recoverable state a re-run reconciles.

    Access is symlink-safe against an *untrusted* repo: the marker is a
    :class:`quarry.safe_paths.SafeRepoPath`, so neither a symlinked leaf nor a
    symlinked ancestor can redirect the create/stat/unlink outside the repo.
    """

    __slots__ = ("_file",)

    _file: SafeRepoPath

    def __new__(cls, root: Path, scope: Scope = Scope.PROJECT) -> Self:
        """Anchor the presence marker under the repo's guarded tool-state tree."""
        self = super().__new__(cls)
        self._file = scope.file(root, "enabled")
        return self

    @property
    def path(self) -> Path:
        """Return the marker file path."""
        return self._file.path

    def is_present(self) -> bool:
        """Return whether a regular-file marker exists (quarry is enabled here)."""
        return self._file.is_regular_file()

    def validate(self) -> None:
        """Refuse an existing non-regular marker before publishing activation."""
        if self.path.exists(follow_symlinks=False) and not self.is_present():
            msg = f"path is not a regular file: {self.path}"
            raise ValueError(msg)

    def write(self) -> bool:
        """Create the marker at mode ``0644``; return whether it was created.

        A present regular marker is left untouched — no mtime bump — and
        ``False`` is returned, so re-enabling is a true idempotent no-op the
        caller can report as such. A non-regular entry at the marker path
        (symlink, directory, …) is refused with ``ValueError`` rather than
        silently reported as present, which would strand an import with no real
        marker (the § 2.11 forbidden state).
        """
        return self._file.create_exclusive("", mode=0o644)

    def remove(self) -> bool:
        """Delete the marker; return whether a regular-file marker was removed.

        A symlink or other non-regular entry at the marker path is not the signal
        quarry wrote, so it is left in place (``False``). Leaves the rest of
        ``.punt-labs/quarry/`` intact — ``disable`` removes only the signal it
        wrote, never the dormant vendored guide (§ 2.9).
        """
        return self._file.remove()
