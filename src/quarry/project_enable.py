"""Register a checkout before committing its activation marker."""

from __future__ import annotations

from typing import TYPE_CHECKING, final

from quarry.api import RegisterRequest
from quarry.enable_contract import EnableResult
from quarry.enablement_state import Activation, Scope
from quarry.ethos_memory import EthosMemoryBootstrap
from quarry.home_paths import QuarryHome
from quarry.project_config import ProjectConfig
from quarry.registrar import Registrar
from quarry.scoped_enablement import ScopedEnablement

if TYPE_CHECKING:
    from pathlib import Path

    from quarry.enable_contract import RegistryClient


@final
class ProjectEnablement:
    """Validate and register a checkout before publishing its activation."""

    __slots__ = ()

    @staticmethod
    def run(
        directory: Path,
        client: RegistryClient,
        collection_override: str = "",
        *,
        scope: Scope = Scope.LOCAL,
        refresh: bool = False,
        clear_opt_out: bool = False,
    ) -> EnableResult:
        """Enable quarry knowledge capture for a project directory.

        The registry is the daemon's (DES-031 I2): coverage is computed from its
        ``RegistrationList`` and a new registration is dispatched via ``client``, never
        a local ``SyncRegistry``.  The project files (config.md, CLAUDE.md, ethos ext)
        are the client's and are written locally.
        """
        directory = ProjectEnablement._enable_root(directory)
        scoped = ScopedEnablement(directory, scope)
        scoped.validate_enable(refresh=refresh, clear_opt_out=clear_opt_out)
        registrar = Registrar(client)
        resolution = registrar.resolve(directory, collection_override)
        project = scope is Scope.PROJECT
        bootstrap = (
            EthosMemoryBootstrap.for_repo(directory)
            if project
            else EthosMemoryBootstrap()
        )
        ethos = bootstrap.run()
        config_path = ""

        def register() -> None:
            nonlocal config_path
            if project:
                config_path = ProjectConfig().write(directory)
            if resolution.created:
                accepted = client.register(
                    RegisterRequest(
                        directory=str(directory),
                        collection=resolution.collection,
                        confirm_registry_only=True,
                    )
                )
                outcome = client.await_task(accepted.task_id)
                if not outcome.is_completed:
                    msg = (
                        outcome.error
                        or f"could not confirm registration ({outcome.status})"
                    )
                    raise ValueError(msg)

        claudemd, permissions = scoped.enable(
            refresh=refresh, clear_opt_out=clear_opt_out, register=register
        )
        activation = Activation.at(directory)
        return EnableResult(
            directory=str(directory),
            collection=resolution.collection,
            captures_collection=f"{resolution.collection}-captures",
            config_path=config_path,
            created_registration=resolution.created,
            covered_by=resolution.covered_by,
            guide_deposited=claudemd.guide_deposited,
            enabled_marker_written=claudemd.enabled_marker_written,
            import_registered=claudemd.import_registered,
            gitignore_ensured=claudemd.gitignore_ensured,
            ethos=ethos,
            permissions=permissions,
            skills_deposited=claudemd.skills_deposited,
            scope=scope,
            inactive_reason="" if activation.enabled else activation.describe(),
        )

    @staticmethod
    def _enable_root(directory: Path) -> Path:
        root = QuarryHome.expanded(directory).resolve()
        if not root.is_dir():
            msg = f"directory not found: {root}"
            raise ValueError(msg)
        return root


enable_project = ProjectEnablement.run
