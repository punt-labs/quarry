"""The enablement exception and activation gate for Quarry's MCP surface."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, Self, final

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import CallToolResult, InputRequiredResult, TextContent

from quarry.activation_reason import Reason
from quarry.client import QuarryClient
from quarry.disable_report import DisableReport
from quarry.enable import disable_project, enable_project
from quarry.enable_report import EnableReport
from quarry.enablement_state import Activation, Scope
from quarry.mcp_catalog import ResourceCatalog
from quarry.mcp_guard import ToolGuard


@final
class CheckoutMcpServer(MCPServer[None]):
    """Do not dispatch data tools in a dormant checkout."""

    # The SDK's Context request type varies by transport; forward it unchanged.
    async def call_tool(
        self,
        name: str,
        arguments: dict[str, object],
        context: Context[None, Any] | None = None,
    ) -> CallToolResult | InputRequiredResult:
        """Keep management tools available while background enablement is off."""
        cwd = Path.cwd()
        state = Activation.governing(cwd)
        if name not in {"status", "enablement"} and state.dormant_checkout:
            command = "quarry enable"
            if state.reason is Reason.PROJECT_OPT_OUT:
                command += " --scope project --clear-opt-out"
            return CallToolResult(
                content=[
                    TextContent(
                        type="text",
                        text=(
                            f"{state.describe()}. Run '{command}' in this "
                            "checkout to turn it on."
                        ),
                    )
                ]
            )
        return await super().call_tool(name, arguments, context)


@final
class EnablementTool:
    """Run the same scoped transitions as the CLI."""

    __slots__ = ("_connect",)

    _connect: Callable[[], QuarryClient]

    def __new__(cls, connect: Callable[[], QuarryClient]) -> Self:
        """Bind the daemon connector used for registration."""
        self = super().__new__(cls)
        self._connect = connect
        return self

    @ToolGuard.wrap
    def enablement(
        self,
        action: Literal["enable", "disable"],
        scope: Literal["local", "project"] = "local",
        *,
        refresh: bool = False,
        opt_out: bool = False,
        clear_opt_out: bool = False,
    ) -> str:
        """Enable or disable Quarry in this checkout or in shared project policy.

        Returns:
            A summary of the selected scope's changes or an Error: message.
        """
        cwd = Activation.governing(Path.cwd()).root
        if action == "enable":
            if opt_out:
                return "Error: opt_out is only available when disabling."
            result = enable_project(
                cwd,
                self._connect(),
                scope=Scope(scope),
                refresh=refresh,
                clear_opt_out=clear_opt_out,
            )
            return "\n".join(EnableReport(result).lines())
        if refresh or clear_opt_out:
            return "Error: refresh and clear_opt_out are only available when enabling."
        disabled = disable_project(
            cwd, self._connect(), scope=Scope(scope), opt_out=opt_out
        )
        return "\n".join(DisableReport(disabled, keep_data=True).lines())


@final
class McpManagement:
    """Bind checkout management and its catalog to the server's client."""

    __slots__ = ()

    @staticmethod
    def register(server: MCPServer[None], connect: Callable[[], QuarryClient]) -> None:
        """Register the enablement tool and the read-only resource catalog."""
        server.add_tool(EnablementTool(connect).enablement)
        ResourceCatalog(connect).register(server)
