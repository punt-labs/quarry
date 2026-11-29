"""Scoped project-capture commands for the Quarry CLI.

The registry is the daemon's (DES-031 I2): ``enable``/``disable`` read coverage
over the wire and register/deregister via the injected client, never a local
``SyncRegistry``.  The project files (config.md, CLAUDE.md, ethos ext) are the
client's and are written/removed locally.  The chunk purge on disable is a
daemon call dispatched fire-and-forget (DES-001).
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Self, final

import typer

from quarry.cli_project import ProjectOutput
from quarry.enablement_state import Activation, Scope
from quarry.project_config import ProjectConfig

if TYPE_CHECKING:
    from quarry.cli_captures import CliPlumbing


@final
class ProjectCli:
    """Serve ``enable``/``disable`` around an injected plumbing bundle."""

    __slots__ = ("_output", "_p")

    _output: ProjectOutput
    _p: CliPlumbing

    def __new__(cls, plumbing: CliPlumbing) -> Self:
        """Bind project enablement commands to shared CLI plumbing."""
        self = super().__new__(cls)
        self._p = plumbing
        self._output = ProjectOutput(plumbing)
        return self

    def register(self, app: typer.Typer) -> None:
        """Attach the scoped enablement and config initialization commands."""
        app.command(name="enable")(self._p.cli_errors(self._enable))
        app.command(name="disable")(self._p.cli_errors(self._disable))
        app.command(name="init")(self._p.cli_errors(self._init))

    def _init(
        self,
        directory: Annotated[
            Path, typer.Argument(help="Project directory (default: cwd)")
        ] = Path(),
    ) -> None:
        """Create the Quarry config without turning on background activity."""
        root = self._directory(directory).expanduser().resolve()
        if not root.is_dir():
            msg = f"directory not found: {root}"
            raise ValueError(msg)
        path = ProjectConfig().write(root)
        self._p.emit({"config_path": path}, f"Quarry config: {path}")

    @staticmethod
    def _directory(directory: Path) -> Path:
        return (
            Activation.governing(Path.cwd()).root if directory == Path() else directory
        )

    @staticmethod
    def _disable_directory(directory: Path | None, *, purge: bool) -> Path:
        if directory is not None:
            return directory
        state = Activation.governing(Path.cwd())
        return state.root if state.enabled or not purge else Path()

    def _enable(
        self,
        directory: Annotated[
            Path, typer.Argument(help="Project directory to enable (default: cwd)")
        ] = Path(),
        *,
        collection: Annotated[
            str, typer.Option("--collection", "-c", help="Override collection name")
        ] = "",
        scope: Annotated[
            Scope, typer.Option(help="Change this checkout or the project")
        ] = Scope.LOCAL,
        refresh: Annotated[
            bool, typer.Option(help="Replace the pinned quarry guide")
        ] = False,
        clear_opt_out: Annotated[
            bool, typer.Option(help="Lift a project opt-out")
        ] = False,
    ) -> None:
        """Enable quarry knowledge capture for a project directory."""
        from quarry.enable import enable_project  # noqa: PLC0415

        # A ValueError (e.g. a --collection that contradicts the covering
        # registration) propagates to the shared _cli_errors boundary: stdout
        # stays empty (no spurious JSON error object under --json), the
        # diagnostic goes to stderr, exit 1.
        # Pass the raw path: enable_project owns normalization
        # (expanduser().resolve()). Resolving here would turn "~/proj" into
        # "./~/proj" before the tilde is ever expanded.
        from quarry.enable_report import EnableReport  # noqa: PLC0415

        result = enable_project(
            self._directory(directory),
            self._p.client(),
            collection_override=collection,
            scope=scope,
            refresh=refresh,
            clear_opt_out=clear_opt_out,
        )
        self._output.emit(result, EnableReport(result).lines())

    def _disable(
        self,
        directory: Annotated[
            Path | None,
            typer.Argument(help="Project directory to disable (default: cwd)"),
        ] = None,
        *,
        keep_data: Annotated[
            bool, typer.Option("--keep-data", help="Keep indexed data (the default)")
        ] = False,
        purge: Annotated[
            bool, typer.Option(help="Delete the disabled collection's indexed data")
        ] = False,
        scope: Annotated[
            Scope, typer.Option(help="Change this checkout or the project")
        ] = Scope.LOCAL,
        opt_out: Annotated[
            bool, typer.Option(help="Record a project-wide opt-out")
        ] = False,
    ) -> None:
        """Disable quarry knowledge capture for a project directory."""
        # disable_project is idempotent: a directory with no covering registration
        # is a no-op success (result.collection == ""), not an error. A covered
        # child is handled too: its own files are removed, the parent's
        # registration and captures are kept, and the exit is 0 with a line
        # naming the parent registration and whether it still captures the
        # directory.
        # Pass the raw path: disable_project owns normalization
        # (expanduser().resolve()). Resolving here would mangle "~/proj".
        from quarry.disable_report import DisableReport  # noqa: PLC0415
        from quarry.enable import disable_project  # noqa: PLC0415

        if purge and keep_data:
            msg = "--purge and --keep-data cannot be combined"
            raise ValueError(msg)
        result = disable_project(
            self._disable_directory(directory, purge=purge),
            self._p.client(),
            keep_data=not purge,
            scope=scope,
            opt_out=opt_out,
        )
        self._output.emit(result, DisableReport(result, keep_data=not purge).lines())
