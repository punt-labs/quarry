"""Disable checkout automation and apply the registry and data retention policy."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Self, final

from quarry.config_verdict import ConfigVerdict
from quarry.enable_contract import DisableResult
from quarry.enablement_state import Activation, Scope
from quarry.home_paths import QuarryHome
from quarry.marker_search import MarkerSearch
from quarry.scoped_enablement import ScopedEnablement

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from quarry.api import RegistrationInfo
    from quarry.claude_permissions import PermissionChange
    from quarry.enable_contract import RegistryClient
    from quarry.enablement_result import DisablementResult

logger = logging.getLogger(__name__)


def disable_project(
    directory: Path,
    client: RegistryClient | Callable[[], RegistryClient],
    *,
    keep_data: bool = True,
    scope: Scope = Scope.LOCAL,
    opt_out: bool = False,
) -> DisableResult:
    """Disable quarry knowledge capture for a project directory.

    Withdraws the selected scope's marker, import, and grants before connecting
    unless a purge requires prior authorization. Leaves the guide and config
    in place. When another scope still enables Quarry, or a local disable
    overrides a shared marker, the registration is kept. Otherwise the
    daemon deregisters the directory, retaining data unless purging was
    requested. The registry is never mutated through a local ``SyncRegistry``.

    A directory with no covering registration is NOT an error: it was never
    enabled, or a prior partial disable already removed it. The local project
    files are still cleaned and the call succeeds, so a retry after a
    mid-teardown failure always converges to fully-disabled. The deregister
    runs AFTER ``Enablement.disable`` so a deregister failure leaves a
    coherent disabled surface (marker-absent, import-absent) with only a
    runtime registration residue a retry converges — never the § 2.11
    forbidden marker-present-without-a-collection state if disabling raises.
    """
    directory = QuarryHome.expanded(directory).resolve()
    edits = None
    if keep_data:
        edits = ScopedEnablement(directory, scope).disable(opt_out=opt_out)
    try:
        registry = client() if callable(client) else client
        action = _DisableOrchestrator(directory, registry, keep_data=keep_data)
    except Exception as exc:
        if edits is None:
            raise
        state = Activation.governing(directory).describe()
        msg = f"{state}. Registry lookup failed: {exc}. Run disable again to clean up."
        raise RuntimeError(msg) from exc
    return action.run(scope, opt_out=opt_out, edits=edits)


@final
class _DisableOrchestrator:
    """Sequence the § 2.3 disable steps in the § 2.11 commit-point order.

    Instances are single-use. Owning the (directory, client, covering,
    keep_data, parent) state as slots lets each fallible step be a named method the
    caller can drive in an explicit order — the same order § 5.4's regression
    test asserts against — and keeps the top-level ``disable_project``
    function a thin driver over one live class.
    """

    __slots__ = ("_client", "_covering", "_directory", "_keep_data", "_parent")

    _directory: Path
    _client: RegistryClient
    _covering: RegistrationInfo | None
    _keep_data: bool
    _parent: str

    def __new__(
        cls,
        directory: Path,
        client: RegistryClient,
        *,
        keep_data: bool,
    ) -> Self:
        from quarry.registrations import Registrations  # noqa: PLC0415

        covering = Registrations.from_list(client.list_registrations()).covering(
            directory
        )
        # A CHILD of a registered parent owns no registration: disable undoes
        # its own files but never deregisters or purges the parent's collection.
        parent = ""
        if covering is not None and covering.directory != str(directory):
            parent, covering = covering.directory, None
        self = super().__new__(cls)
        self._parent = parent
        self._directory = directory
        self._client = client
        self._covering = covering
        self._keep_data = keep_data
        return self

    def run(
        self,
        scope: Scope,
        *,
        opt_out: bool,
        edits: tuple[DisablementResult, PermissionChange] | None,
    ) -> DisableResult:
        """Drive the ordered steps and assemble the result."""
        shared_guide = (
            scope is Scope.LOCAL
            and Scope.PROJECT.file(self._directory, "enabled").is_regular_file()
        )
        self._validate_purge(shared=shared_guide)
        claudemd, permissions = edits or ScopedEnablement(
            self._directory, scope
        ).disable(opt_out=opt_out)
        activation = Activation.at(self._directory)
        markers = (
            MarkerSearch(self._directory, self._parent).markers()
            if self._parent
            else ()
        )
        registration_kept = activation.enabled or shared_guide
        removed = self._cleanup(keep=registration_kept)
        collection = self._covering.collection if self._covering is not None else ""
        config = ConfigVerdict.of(self._directory)
        return DisableResult(
            directory=str(self._directory),
            collection=collection,
            captures_collection=f"{collection}-captures" if collection else "",
            removed=removed,
            import_pruned=claudemd.import_pruned,
            enabled_marker_removed=claudemd.enabled_marker_removed,
            permissions=permissions,
            covered_by=self._parent,
            capturing_marker=str(markers[0]) if markers else "",
            also_capturing=tuple(map(str, markers[1:])),
            config_kept=config is not ConfigVerdict.ABSENT,
            config_why=config.value,
            shared_guide=shared_guide,
            scope=scope,
            registration_kept=registration_kept,
        )

    def _cleanup(self, *, keep: bool) -> int:
        """Clean up only a registration owned by this checkout and now dormant."""
        if keep or self._covering is None:
            return 0
        removed = self._deregister_covering()
        self._purge_captures()
        return removed

    def _validate_purge(self, *, shared: bool) -> None:
        if shared and not self._keep_data and self._covering is not None:
            msg = (
                "Local disable cannot purge a shared registration; use --scope project"
            )
            raise ValueError(msg)

    def _deregister_covering(self) -> int:
        """Deregister the covering collection via the daemon; return removed row count.

        Runs AFTER the § 2.11 commit point so a deregister failure leaves a
        coherent disabled surface — never marker-present + import-present
        with no functional collection behind them.
        """
        if self._covering is None:
            return 0
        from quarry.api import DeregisterRequest  # noqa: PLC0415

        collection = self._covering.collection
        return self._client.deregister(
            DeregisterRequest(collection=collection, keep_data=self._keep_data)
        ).removed

    def _purge_captures(self) -> None:
        """Best-effort delete the ``-captures`` sibling; log and swallow rejections.

        Once the registration is gone a retry cannot re-derive the captures
        name, so this is the one attempt. A rejection here does not fail the
        whole command — the primary teardown already succeeded.
        """
        if self._covering is None or self._keep_data:
            return
        from quarry.api import DeleteCollectionRequest  # noqa: PLC0415
        from quarry.client.errors import QuarryError  # noqa: PLC0415

        captures = f"{self._covering.collection}-captures"
        try:
            self._client.delete_collection(DeleteCollectionRequest(name=captures))
        except QuarryError:
            logger.warning(
                "captures purge for %s was rejected; its chunks may remain, but "
                "the project is fully disabled (deregistered + local files removed)",
                captures,
            )
