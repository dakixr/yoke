"""Model-facing low-context MCP tools."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Annotated, Protocol, cast, override

from pydantic import Field, WithJsonSchema

from yoke._json import JsonObject
from yoke.agent.models import Message
from yoke.agent.tools.base import Closeable, LocalTool

if TYPE_CHECKING:
    from collections.abc import Callable

    from yoke.mcp.config import McpServerConfig, McpSessionPolicy


class McpToolManager(Protocol):
    """Minimal manager contract used by the model-facing MCP tools."""

    def inspect(
        self,
        *,
        server: str | None = None,
        query: str | None = None,
        include_schemas: bool = False,
    ) -> dict[str, object]: ...

    def call_tool(
        self,
        *,
        server: str,
        tool: str,
        arguments: JsonObject,
        cancel_requested: Callable[[], bool],
    ) -> dict[str, object]: ...

    def close(self) -> None: ...


class LazyMcpManager:
    """Delay MCP client and HTTP transport imports until an MCP tool executes."""

    def __init__(
        self,
        *,
        root: Path,
        home: Path,
        session_policy: McpSessionPolicy | None = None,
        base_environment: Mapping[str, str] | None = None,
    ) -> None:
        self.base_environment = base_environment
        self.root = root.resolve()
        self.home = home.resolve()
        self.session_policy = session_policy
        self._manager_lock = Lock()
        self._inner: McpToolManager | None = None

    def enabled_servers(self) -> tuple[McpServerConfig, ...]:
        """Read effective server config without initializing the MCP client."""
        from yoke.mcp.config import load_mcp_config

        config = load_mcp_config(
            root=self.root,
            home=self.home,
            session_policy=self.session_policy,
        )
        return config.enabled_servers

    def inspect(
        self,
        *,
        server: str | None = None,
        query: str | None = None,
        include_schemas: bool = False,
    ) -> dict[str, object]:
        return self._manager().inspect(
            server=server,
            query=query,
            include_schemas=include_schemas,
        )

    def call_tool(
        self,
        *,
        server: str,
        tool: str,
        arguments: JsonObject,
        cancel_requested: Callable[[], bool],
    ) -> dict[str, object]:
        return self._manager().call_tool(
            server=server,
            tool=tool,
            arguments=arguments,
            cancel_requested=cancel_requested,
        )

    def close(self) -> None:
        """Close the real manager only when one was created."""
        with self._manager_lock:
            manager = self._inner
            self._inner = None
        if manager is not None:
            manager.close()

    def _manager(self) -> McpToolManager:
        manager = self._inner
        if manager is not None:
            return manager
        with self._manager_lock:
            manager = self._inner
            if manager is None:
                from yoke.mcp.manager import McpManager

                manager = McpManager.from_paths(
                    root=self.root,
                    home=self.home,
                    session_policy=self.session_policy,
                    base_environment=self.base_environment,
                )
                self._inner = manager
            return manager


class McpInspectTool(LocalTool):
    """Inspect configured MCP servers without exposing the full catalog eagerly."""

    name = "mcp_inspect"
    description = (
        "Inspect configured MCP servers and compact tool metadata. Use this before "
        "mcp_call when you need to discover available MCP-backed capabilities."
    )
    execute_in_process = True

    server: str | None = Field(
        default=None,
        description="Optional MCP server name to inspect.",
    )
    query: str | None = Field(
        default=None,
        description="Optional case-insensitive filter for tool names/descriptions.",
    )
    include_schemas: bool = Field(
        default=False,
        description="Include compact input schemas for matching tools.",
    )

    def catalog_instruction(self) -> Message | None:
        """Return the catalog captured when this tool was registered."""
        message = self.binding_value("mcp_catalog_instruction")
        return message if isinstance(message, Message) else None

    @override
    def execute(self) -> dict[str, object]:
        """Return compact MCP server/tool metadata."""
        return self._manager().inspect(
            server=self.server,
            query=self.query,
            include_schemas=self.include_schemas,
        )

    def _manager(self) -> McpToolManager:
        manager = self._context.get("mcp_manager")
        if manager is None:
            raise RuntimeError("MCP manager is not configured")
        return cast(McpToolManager, manager)

    @override
    def owned_resources(self) -> tuple[Closeable, ...]:
        """Return the shared MCP manager owned by this tool registration."""
        return (self._manager(),)


class McpCallTool(LocalTool):
    """Call one configured MCP server tool."""

    name = "mcp_call"
    description = (
        "Call a tool exposed by a configured MCP server. Prefer mcp_inspect first "
        "to discover server and tool names. Pass only the selected tool arguments."
    )
    execute_in_process = True

    server: str = Field(description="Configured MCP server name.", min_length=1)
    tool: str = Field(description="MCP tool name on that server.", min_length=1)
    # Pin the schema models have always seen: a free-form object, no JSON $defs.
    arguments: Annotated[
        JsonObject,
        WithJsonSchema(
            {"additionalProperties": True, "title": "Arguments", "type": "object"}
        ),
    ] = Field(
        default_factory=dict,
        description="JSON object of arguments to pass to the MCP tool.",
    )

    @override
    def execute(self) -> dict[str, object]:
        """Call the selected MCP tool."""
        return self._manager().call_tool(
            server=self.server,
            tool=self.tool,
            arguments=self.arguments,
            cancel_requested=self._is_cancel_requested,
        )

    def _manager(self) -> McpToolManager:
        manager = self._context.get("mcp_manager")
        if manager is None:
            raise RuntimeError("MCP manager is not configured")
        return cast(McpToolManager, manager)

    @override
    def owned_resources(self) -> tuple[Closeable, ...]:
        """Return the shared MCP manager owned by this tool registration."""
        return (self._manager(),)


def _render_available_mcp_servers_message(
    servers: Sequence[McpServerConfig],
) -> Message:
    """Render a compact system message listing enabled MCP servers."""
    lines = [
        "Available MCP servers:",
        "If a server matches the task or the user asks to use MCP, call `mcp_inspect` before choosing a tool. Pass the matching `server` name when known.",
    ]
    for server in servers:
        description = (
            " ".join(server.description.split())
            if server.description is not None
            else ""
        )
        if description:
            lines.append(f"- {server.name}: {description}")
        else:
            lines.append(f"- {server.name}")
    return Message.system("\n".join(lines))


def register_mcp_tools(manager: LazyMcpManager) -> tuple[LocalTool, ...]:
    """Return the compact MCP tools when at least one server is configured."""
    servers = manager.enabled_servers()
    if not servers:
        return ()
    return (
        McpInspectTool.bind(
            mcp_manager=manager,
            mcp_catalog_instruction=_render_available_mcp_servers_message(servers),
        ),
        McpCallTool.bind(mcp_manager=manager),
    )
