"""Registry port and result values for scoped project enablement."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from quarry.claude_permissions import PermissionChange
from quarry.config_verdict import ConfigVerdict
from quarry.enablement_state import Scope
from quarry.ethos_memory import EthosMemoryResult

if TYPE_CHECKING:
    from quarry.api import (
        DeleteCollectionRequest,
        DeregisterAccepted,
        DeregisterRequest,
        RegisterRequest,
        RegistrationList,
        TaskAccepted,
    )
    from quarry.client.task import TaskOutcome
    from quarry.skills_install import SkillOutcome

_KEPT_CONFIG = {
    ConfigVerdict.DEFAULT.value: "  Config file kept",
    ConfigVerdict.UNREADABLE.value: (
        "  Config file kept (it could not be read, so it is not applied; "
        "delete it if it is stale)"
    ),
    ConfigVerdict.LINKED.value: (
        "  config.md is behind a symlink (the file or a parent directory) "
        "and was left in place"
    ),
}


class RegistryClient(Protocol):
    """The daemon-registry surface enable/disable need — the client is the adapter.

    Depending on this port (not the concrete ``QuarryClient``) keeps enable/disable
    off the client package's import graph and lets a test supply an in-memory
    stand-in.
    """

    def list_registrations(self) -> RegistrationList:
        """Read the daemon's active directory registrations and retained markers."""
        ...

    def register(self, req: RegisterRequest) -> TaskAccepted:
        """Queue a directory registration and return its accepted task identifier."""
        ...

    def await_task(self, task_id: str) -> TaskOutcome:
        """Wait for the daemon to report a registration decision."""
        ...

    def deregister(self, req: DeregisterRequest) -> DeregisterAccepted:
        """Queue removal of a directory registration under its keep-data policy."""
        ...

    def delete_collection(self, req: DeleteCollectionRequest) -> TaskAccepted:
        """Queue deletion of a collection's stored content."""
        ...


@dataclass(frozen=True, slots=True)
class EnableResult:
    """Result of enabling quarry for a project directory.

    The four CLAUDE.md/.gitignore fields track the § 2.3 steps: guide
    deposit, ``enabled`` marker, ``@``-import line, and ``.gitignore`` entry.
    ``ethos`` is the bootstrap's own per-handle outcome, carried whole rather
    than flattened into parallel lists. ``permissions`` is the § 2.8 allow-rule
    grant in the repo's ``.claude/settings.json``. ``skills_deposited``
    is the cross-harness skill-deposit outcome, passed through from
    ``Enablement.enable()`` unchanged.  ``covered_by`` is the parent
    registration reused instead of registering this directory, else empty.
    """

    directory: str
    collection: str
    captures_collection: str
    config_path: str = ""
    created_registration: bool = False
    covered_by: str = ""
    guide_deposited: bool = False
    enabled_marker_written: bool = False
    import_registered: bool = False
    gitignore_ensured: bool = False
    ethos: EthosMemoryResult = field(default_factory=EthosMemoryResult)
    permissions: PermissionChange = field(default_factory=PermissionChange)
    skills_deposited: tuple[SkillOutcome, ...] = ()
    scope: Scope = Scope.PROJECT
    inactive_reason: str = ""

    @property
    def heading(self) -> str:
        """Distinguish configured project policy from effective local activation."""
        if self.inactive_reason:
            return f"Configured Quarry for {self.directory}; {self.inactive_reason}"
        return f"Enabled quarry for {self.directory}"

    @property
    def exclusions_summary(self) -> str:
        """Name the ignore policy updated by this scope."""
        if self.scope is Scope.PROJECT:
            return "  .gitignore excludes captures and lock files"
        return "  Git exclusions updated"

    def permission_summary(self) -> list[str]:
        """Describe changes or existing shared rules without claiming local grants."""
        unchanged = (
            "  Quarry permission rules already in .claude/settings.json"
            if self.scope is Scope.PROJECT
            else ""
        )
        return self.permissions.lines(
            "Added quarry permission rules to", unchanged=unchanged
        )


@dataclass(frozen=True, slots=True)
class DisableResult:
    """Describe registry removal and the asynchronous purge after disabling Quarry.

    Result of disabling quarry.  ``removed`` is the registry file count the
    daemon reported synchronously; the chunk purge runs as a background task.

    ``disable`` is non-destructive of the vendored guide (§ 2.9): it prunes the
    ``@``-import line and deletes the ``enabled`` marker, leaving the deposited
    ``.punt-labs/quarry/CLAUDE.md`` dormant on disk.

    ``covered_by`` is the parent registration left in place when the directory
    was only covered by it (nothing of the parent's is deregistered or purged).
    ``capturing_marker`` is the directory whose ``enabled`` marker still keeps
    capture live under the child once its own marker is gone (empty when none
    does); it is found by the session-start hook's own search.  ``also_capturing``
    holds the markers beyond it, nearest first: disabling the nearest leaves the
    next one still found.  ``config_kept`` is
    whether the child's ``config.md`` was left in place: it changes what the
    hooks do, so removing it would discard the user's opt-outs.
    ``config_why`` refines a kept config: ``"unreadable"`` (the hooks cannot read
    it and apply nothing from it) or ``"linked"`` (it, or a directory above it, is
    a symlink).
    """

    directory: str
    collection: str
    captures_collection: str
    removed: int = 0
    config_removed: bool = False
    import_pruned: bool = False
    enabled_marker_removed: bool = False
    permissions: PermissionChange = field(default_factory=PermissionChange)
    covered_by: str = ""
    capturing_marker: str = ""
    also_capturing: tuple[str, ...] = ()
    config_kept: bool = False
    config_why: str = ""
    shared_guide: bool = False
    scope: Scope = Scope.PROJECT
    registration_kept: bool = False

    def kept_config_lines(self) -> list[str]:
        """Describe the config preserved by this disable operation."""
        if not self.config_kept:
            return []
        return [
            _KEPT_CONFIG.get(
                self.config_why,
                "  Config file kept (it has settings of yours; delete it to drop them)",
            )
        ]
