"""Apply a scope's activation edits without touching the other scope."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Self, final

from quarry.checkout_activation_files import CheckoutActivationFiles
from quarry.claude_permissions import PermissionChange, ProjectPermissions
from quarry.enablement import Enablement
from quarry.enablement_result import DisablementResult, EnablementResult
from quarry.enablement_state import Activation, Scope
from quarry.file_lock import FileLock
from quarry.personal_off import PersonalOff
from quarry.personal_paths import PersonalPaths

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path


@final
class ScopedEnablement:
    """Coordinate a scope's marker, guidance, grants and personal override."""

    __slots__ = ("_root", "_scope")

    _root: Path
    _scope: Scope

    def __new__(cls, root: Path, scope: Scope) -> Self:
        """Bind activation edits to one checkout and scope."""
        self = super().__new__(cls)
        self._root = root
        self._scope = scope
        return self

    def validate_enable(self, *, refresh: bool, clear_opt_out: bool) -> None:
        """Validate options and path policy before contacting the registry."""
        project = self._scope is Scope.PROJECT
        if clear_opt_out and not project:
            msg = "--clear-opt-out requires --scope project"
            raise ValueError(msg)
        self._validate_opt_out(clear_opt_out=clear_opt_out)
        if not project:
            PersonalOff(self._root).validate_clear()
        if not project and self._shared_enabled() and refresh:
            msg = (
                "Refresh the shared guide with quarry enable --scope project --refresh"
            )
            raise ValueError(msg)

    def _validate_opt_out(self, *, clear_opt_out: bool) -> None:
        own_opt_out = Scope.PROJECT.file(self._root, "opt-out").path
        opt_out = Activation.opt_out(self._root)
        if opt_out is None and own_opt_out.exists(follow_symlinks=False):
            opt_out = own_opt_out
        if opt_out is not None and (not clear_opt_out or opt_out != own_opt_out):
            msg = (
                f"Quarry is opted out by {opt_out}; "
                "use --scope project --clear-opt-out at its root"
            )
            raise ValueError(msg)

    def enable(
        self,
        *,
        refresh: bool,
        clear_opt_out: bool,
        register: Callable[[], None],
    ) -> tuple[EnablementResult, PermissionChange]:
        """Enable the intended scope, or lift the local override of a shared marker."""
        self.validate_enable(refresh=refresh, clear_opt_out=clear_opt_out)
        project = self._scope is Scope.PROJECT
        opt_out = Scope.PROJECT.file(self._root, "opt-out")
        if not project and self._shared_enabled():
            with self._local_override(shared=True):
                register()
            return EnablementResult(
                guide_deposited=False,
                enabled_marker_written=False,
                import_registered=False,
                gitignore_ensured=False,
            ), ProjectPermissions(self._root, self._scope).retire(
                prepare=PersonalPaths(self._root).verify
            )
        excluded = (
            False if project else PersonalPaths(self._root).verify(*self._targets())
        )
        permissions = ProjectPermissions(self._root, self._scope)
        grants = PermissionChange()

        def prepare_commit() -> None:
            nonlocal grants
            grants = permissions.grant()
            register()

        with (
            FileLock.shared(self._root / self._scope.host),
            self._local_override(shared=False),
        ):
            outcome = Enablement(
                CheckoutActivationFiles(
                    self._root,
                    self._scope,
                    refresh=refresh,
                    before_marker=prepare_commit,
                )
            ).enable()
            if project and clear_opt_out:
                opt_out.remove()
        if excluded:
            outcome = replace(outcome, gitignore_ensured=True)
        return outcome, grants

    @contextmanager
    def _local_override(self, *, shared: bool) -> Generator[None]:
        """Lift only an existing personal denial, after registration succeeds."""
        if self._scope is Scope.PROJECT:
            yield
            return
        disabled = Scope.LOCAL.file(self._root, "disabled")
        if not self._has_override(disabled.path):
            # A later disable during registration must not be removed at commit.
            yield
            return
        if shared:
            PersonalPaths(self._root).verify(disabled.path)
        override = PersonalOff(self._root)
        override.prepare_enable(disabled)
        failure: BaseException | None = None
        try:
            yield
        except BaseException as exc:
            failure = exc
            raise
        finally:
            if failure is None:
                override.finish_enable(disabled)
            else:
                # The checkout may have changed during the registry round trip.
                # Preserve the original refusal or cancellation and restore off.
                failure.add_note(override.retain(disabled))

    def _has_override(self, disabled: Path) -> bool:
        """Include a redirected local marker so path verification can refuse it."""
        return disabled.exists(follow_symlinks=False) or PersonalOff.active(self._root)

    def disable(self, *, opt_out: bool) -> tuple[DisablementResult, PermissionChange]:
        """Withdraw the selected scope's edits, retaining dormant vendored data."""
        if opt_out and self._scope is not Scope.PROJECT:
            msg = "--opt-out requires --scope project"
            raise ValueError(msg)
        try:
            return self._withdraw(opt_out=opt_out)
        except (OSError, ValueError) as exc:
            if self._scope is Scope.PROJECT:
                raise
            state = PersonalOff(self._root).hold()
            msg = (
                f"{state} Checkout cleanup failed: {exc}. Run disable again to finish."
            )
            if isinstance(exc, ValueError):
                raise ValueError(msg) from exc
            raise OSError(msg) from exc

    def _withdraw(self, *, opt_out: bool) -> tuple[DisablementResult, PermissionChange]:
        host = self._root / self._scope.host
        marker = self._scope.file(self._root, "enabled")
        teardown = marker.is_regular_file() or host.is_file()
        override = self._prepare_disable(host, teardown=teardown)
        outcome = DisablementResult(import_pruned=False, enabled_marker_removed=False)
        if teardown or opt_out:
            with FileLock.shared(host):
                outcome = Enablement(
                    CheckoutActivationFiles(self._root, self._scope)
                ).disable()
                if opt_out:
                    self._scope.file(self._root, "opt-out").create_exclusive(
                        "", mode=0o644
                    )
        # A shared marker can disappear temporarily on a branch switch. Only
        # an explicit personal enable may clear the existing local override.
        if override:
            Scope.LOCAL.file(self._root, "disabled").create_exclusive("", mode=0o644)
        return outcome, ProjectPermissions(self._root, self._scope).revoke()

    def _shared_enabled(self) -> bool:
        return Scope.PROJECT.file(self._root, "enabled").is_regular_file()

    def _prepare_disable(self, host: Path, *, teardown: bool) -> bool:
        """Validate personal edits and decide whether to write a new override."""
        if self._scope is Scope.PROJECT:
            return False
        shared = self._shared_enabled()
        targets = self._local_disable_targets(host, teardown=teardown, shared=shared)
        if targets:
            PersonalPaths(self._root).verify(*targets)
        return shared

    def _local_disable_targets(
        self, host: Path, *, teardown: bool, shared: bool
    ) -> tuple[Path, ...]:
        host_lock = host.with_name(f".{host.name}.punt-import.lock")
        settings = self._root / ".claude" / self._scope.settings
        marker = self._scope.file(self._root, "enabled")
        targets = (host, host_lock, marker.path) if teardown else ()
        if settings.exists(follow_symlinks=False):
            targets = (
                *targets,
                settings,
                settings.with_name(f".{settings.name}.punt-import.lock"),
            )
        disabled = Scope.LOCAL.file(self._root, "disabled").path
        if shared or disabled.exists(follow_symlinks=False):
            return (*targets, disabled)
        return targets

    def _targets(self) -> tuple[Path, ...]:
        host = self._root / self._scope.host
        settings = self._root / ".claude" / self._scope.settings
        return (
            host,
            host.with_name(f".{host.name}.punt-import.lock"),
            settings,
            settings.with_name(f".{settings.name}.punt-import.lock"),
            *(
                self._scope.file(self._root, name).path
                for name in (
                    "CLAUDE.md",
                    ".vendored-manifest",
                    "enabled",
                    "disabled",
                )
            ),
        )
