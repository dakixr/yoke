"""Attach client tools without changing ordinary CLI/SDK tool registration."""

from __future__ import annotations

from weakref import WeakSet

from yoke.agent.loop.agent import RuntimeAgent
from yoke.agent.models import Message
from yoke.agent.tools import LocalTool
from yoke.agent.tools.client import client_tools
from yoke.agent.tools.context import (
    RegisterTools,
    ToolRegistrationContext,
    ToolRegistrationResult,
    normalize_tool_registration,
)
from yoke.agent.tools.mcp import LazyMcpManager, register_mcp_tools

# Wrapped factories, so a session's factory is never wrapped twice.
_CLIENT_FACTORIES: WeakSet[RegisterTools] = WeakSet()


def install_client_tools(agent: RuntimeAgent) -> None:
    agent.configure_session_tools(
        wrap_factory=client_tool_factory, refresh=False, sync_context=False
    )


def client_tool_factory(
    original: RegisterTools | None, initial_tools: tuple[LocalTool, ...]
) -> RegisterTools:
    if original is not None and original in _CLIENT_FACTORIES:
        return original

    def register(context: ToolRegistrationContext) -> ToolRegistrationResult:
        base = normalize_tool_registration(
            original(context) if original else initial_tools
        )
        client = context.session.client_session
        if client is None:
            return base
        tools = list(base.tools)
        names = {tool.name for tool in tools}
        extras = (
            list(client_tools(client.turn_actions()))
            if client.config.kind == "acp"
            else []
        )
        policy = context.session.mcp_policy
        if policy is not None and policy.injected_servers:
            extras.extend(
                register_mcp_tools(
                    LazyMcpManager(
                        root=context.root,
                        home=context.home,
                        session_policy=policy,
                        base_environment=context.session.environment,
                    )
                )
            )
        tools.extend(tool for tool in extras if tool.name not in names)
        instructions = list(base.system_messages)
        if client.config.kind == "acp" and client.config.mode == "plan":
            instructions.append(
                Message.system(
                    "The client selected plan mode. Inspect files and develop a plan. File mutations, command execution, and unclassified MCP calls are blocked until the client switches mode."
                )
            )
        if client.config.additional_directories:
            instructions.append(
                Message.system(
                    "Additional workspace directories authorized by the client:\n"
                    + "\n".join(client.config.additional_directories)
                )
            )
        return ToolRegistrationResult(tools=tools, system_messages=instructions)

    _CLIENT_FACTORIES.add(register)
    return register
