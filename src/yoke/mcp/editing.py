"""Shared MCP configuration mutations used by CLI and HTTP clients."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import cast

from pydantic import BaseModel, ConfigDict, Field, StrictStr, TypeAdapter

from yoke._file_io import atomic_write_text
from yoke.mcp.config import (
    GLOBAL_MCP_CONFIG_RELATIVE_PATH,
    MCP_CONFIG_RELATIVE_PATH,
    McpServerConfig,
    load_mcp_config,
    server_supports_tool,
)

_STR_LIST = TypeAdapter(list[StrictStr])


class _PersistedServerEntry(BaseModel):
    model_config = ConfigDict(extra="allow")

    transport: str
    enabled: bool
    description: str | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] | None = None
    env_vars: list[str] = Field(default_factory=list)
    cwd: str | None = None
    url: str | None = None
    required: bool = False
    startup_timeout_sec: float = 10.0
    tool_timeout_sec: float = 60.0
    enabled_tools: list[str] | None = None
    disabled_tools: list[str] = Field(default_factory=list)
    verify: bool = True

    @classmethod
    def from_config(cls, server: McpServerConfig) -> dict[str, object]:
        model = cls(
            transport=server.transport,
            enabled=server.enabled,
            description=server.description,
            command=server.command,
            args=list(server.args),
            env=dict(server.env) if server.env else None,
            env_vars=list(server.env_vars),
            cwd=str(server.cwd) if server.cwd is not None else None,
            url=server.url,
            required=server.required,
            startup_timeout_sec=server.startup_timeout_sec,
            tool_timeout_sec=server.tool_timeout_sec,
            enabled_tools=(
                list(server.enabled_tools) if server.enabled_tools is not None else None
            ),
            disabled_tools=list(server.disabled_tools),
            verify=server.verify,
        )
        return {
            "transport": server.transport,
            "enabled": server.enabled,
            **model.model_dump(exclude_defaults=True),
        }


def persisted_mcp_scope_path(
    *,
    root: Path,
    home: Path,
    scope: str,
) -> Path:
    """Return the config file used by one persistent MCP mutation scope."""
    if scope == "repo":
        return root.resolve() / MCP_CONFIG_RELATIVE_PATH
    if scope == "global":
        return home.resolve() / GLOBAL_MCP_CONFIG_RELATIVE_PATH
    raise ValueError("Persistent MCP scope must be `repo` or `global`.")


def patch_persisted_mcp_server(
    *,
    root: Path,
    home: Path,
    scope: str,
    server: McpServerConfig,
    enabled: bool | None = None,
    enabled_tools: tuple[str, ...] | None = None,
    disabled_tools: tuple[str, ...] | None = None,
    update_enabled_tools: bool = False,
    update_disabled_tools: bool = False,
) -> McpServerConfig:
    """Persist selected MCP server policy fields and return effective config."""

    def mutate(entry: dict[str, object]) -> None:
        if enabled is not None:
            entry["enabled"] = enabled
        if update_enabled_tools:
            if enabled_tools is None:
                entry.pop("enabled_tools", None)
            else:
                entry["enabled_tools"] = list(enabled_tools)
        if update_disabled_tools:
            if disabled_tools:
                entry["disabled_tools"] = list(disabled_tools)
            else:
                entry.pop("disabled_tools", None)

    return _edit_persisted_server(
        root=root, home=home, scope=scope, server=server, mutate=mutate
    )


def set_persisted_mcp_server_enabled(
    *,
    root: Path,
    home: Path,
    scope: str,
    server: McpServerConfig,
    enabled: bool,
) -> McpServerConfig:
    """Persist one server enabled flag in repo or global MCP config."""
    return patch_persisted_mcp_server(
        root=root,
        home=home,
        scope=scope,
        server=server,
        enabled=enabled,
    )


def toggle_persisted_mcp_tool(
    *,
    root: Path,
    home: Path,
    scope: str,
    server: McpServerConfig,
    tool_name: str,
) -> McpServerConfig:
    """Toggle one tool using the same allow/deny semantics as the CLI menu."""
    currently_enabled = server_supports_tool(server, tool_name)

    def mutate(entry: dict[str, object]) -> None:
        _toggle_tool_entry(
            entry, tool_name=tool_name, currently_enabled=currently_enabled
        )

    return _edit_persisted_server(
        root=root, home=home, scope=scope, server=server, mutate=mutate
    )


def _edit_persisted_server(
    *,
    root: Path,
    home: Path,
    scope: str,
    server: McpServerConfig,
    mutate: Callable[[dict[str, object]], None],
) -> McpServerConfig:
    path = persisted_mcp_scope_path(root=root, home=home, scope=scope)
    existing = load_mcp_config(root=root, home=home)
    base_server = _find_server(existing.servers, server.name) or server
    payload = _load_mcp_json(path)
    entry = _ensure_server_entry(payload, base_server)
    mutate(entry)
    atomic_write_text(path, json.dumps(payload, indent=2) + "\n")
    updated = load_mcp_config(root=root, home=home)
    return _find_server(updated.servers, server.name) or server


def _toggle_tool_entry(
    entry: dict[str, object],
    *,
    tool_name: str,
    currently_enabled: bool,
) -> None:
    raw_enabled = entry.get("enabled_tools")
    enabled_tools = (
        None if raw_enabled is None else _STR_LIST.validate_python(raw_enabled)
    )
    raw_disabled = entry.get("disabled_tools")
    disabled_tools = (
        [] if raw_disabled is None else _STR_LIST.validate_python(raw_disabled)
    )
    if currently_enabled:
        if enabled_tools is not None:
            enabled_tools = [item for item in enabled_tools if item != tool_name]
        elif tool_name not in disabled_tools:
            disabled_tools.append(tool_name)
    else:
        disabled_tools = [item for item in disabled_tools if item != tool_name]
        if enabled_tools is not None and tool_name not in enabled_tools:
            enabled_tools.append(tool_name)
    _apply_optional_list(entry, "enabled_tools", enabled_tools)
    _apply_optional_list(entry, "disabled_tools", disabled_tools or None)


def _apply_optional_list(
    entry: dict[str, object], key: str, values: list[str] | None
) -> None:
    if values is None:
        entry.pop(key, None)
    else:
        entry[key] = values


def _load_mcp_json(path: Path) -> dict[str, object]:
    if not path.is_file():
        return {"mcp_servers": {}}
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"Invalid MCP config `{path}`: expected a JSON object")
    servers = payload.get("mcp_servers")
    if servers is None and "mcpServers" in payload:
        servers = payload.pop("mcpServers")
    if servers is None:
        servers = {}
    if not isinstance(servers, dict):
        raise ValueError(f"Invalid MCP config `{path}`: mcp_servers must be an object")
    payload["mcp_servers"] = servers
    return payload


def _ensure_server_entry(
    payload: dict[str, object],
    server: McpServerConfig,
) -> dict[str, object]:
    raw_servers = payload.setdefault("mcp_servers", {})
    if not isinstance(raw_servers, dict):
        raise ValueError("mcp_servers must be an object")
    servers = cast(dict[str, object], raw_servers)
    raw_entry = servers.get(server.name)
    if not isinstance(raw_entry, dict):
        entry = _PersistedServerEntry.from_config(server)
        servers[server.name] = entry
        return entry
    entry = cast(dict[str, object], raw_entry)
    if "command" not in entry and server.command is not None:
        entry.update(_PersistedServerEntry.from_config(server))
    return entry


def _find_server(
    servers: tuple[McpServerConfig, ...],
    name: str,
) -> McpServerConfig | None:
    return next((server for server in servers if server.name == name), None)
