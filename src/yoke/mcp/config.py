"""MCP configuration loading."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, cast

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationError,
    model_validator,
)

MCP_CONFIG_RELATIVE_PATH = Path(".yoke") / "mcp.json"
GLOBAL_MCP_CONFIG_RELATIVE_PATH = Path(".yoke") / "mcp.json"
SUPPORTED_TRANSPORTS = {"stdio", "streamable-http"}


def _strip_non_empty(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("Expected a non-empty string")
    return stripped


_NonEmptyStr = Annotated[StrictStr, AfterValidator(_strip_non_empty)]
_PositiveNumber = Annotated[StrictFloat | StrictInt, Field(gt=0)]


class _RawServerEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    description: _NonEmptyStr | None = None
    transport: _NonEmptyStr | None = None
    enabled: StrictBool = True
    command: _NonEmptyStr | None = None
    args: tuple[StrictStr, ...] = ()
    env: dict[StrictStr, StrictStr] | None = None
    env_vars: tuple[StrictStr, ...] = ()
    cwd: _NonEmptyStr | None = None
    url: _NonEmptyStr | None = None
    required: StrictBool = False
    startup_timeout_sec: _PositiveNumber = 10.0
    tool_timeout_sec: _PositiveNumber = 60.0
    enabled_tools: tuple[StrictStr, ...] | None = None
    disabled_tools: tuple[StrictStr, ...] = ()
    headers: dict[StrictStr, StrictStr] | None = None
    verify: StrictBool = True

    @model_validator(mode="before")
    @classmethod
    def _drop_null_defaults(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        return {key: value for key, value in data.items() if value is not None}

    def to_config(self, *, name: str, source_path: Path, root: Path) -> McpServerConfig:
        transport = self.transport or (
            "streamable-http" if self.url is not None else "stdio"
        )
        if transport == "stdio" and self.command is None:
            raise ValueError(
                f"Invalid MCP config `{source_path}`: stdio server `{name}` needs command"
            )
        return McpServerConfig(
            name=name,
            description=self.description,
            transport=transport,
            enabled=self.enabled,
            command=self.command,
            args=self.args,
            env=dict(self.env) if self.env is not None else None,
            env_vars=self.env_vars,
            cwd=_resolve_cwd(self.cwd, source_path=source_path, root=root),
            url=self.url,
            required=self.required,
            startup_timeout_sec=float(self.startup_timeout_sec),
            tool_timeout_sec=float(self.tool_timeout_sec),
            enabled_tools=self.enabled_tools,
            disabled_tools=self.disabled_tools,
            headers=dict(self.headers) if self.headers is not None else None,
            verify=self.verify,
            source_path=source_path,
        )


@dataclass(slots=True, frozen=True)
class McpServerConfig:
    """Configuration for one MCP server."""

    name: str
    transport: str = "stdio"
    enabled: bool = True
    command: str | None = None
    args: tuple[str, ...] = ()
    env: dict[str, str] | None = None
    env_vars: tuple[str, ...] = ()
    cwd: Path | None = None
    url: str | None = None
    required: bool = False
    startup_timeout_sec: float = 10.0
    tool_timeout_sec: float = 60.0
    enabled_tools: tuple[str, ...] | None = None
    disabled_tools: tuple[str, ...] = ()
    headers: dict[str, str] | None = None
    verify: bool = True
    source_path: Path | None = None
    description: str | None = None


@dataclass(slots=True, frozen=True)
class McpConfig:
    """Merged MCP configuration."""

    servers: tuple[McpServerConfig, ...]
    paths: tuple[Path, ...] = ()

    @property
    def enabled_servers(self) -> tuple[McpServerConfig, ...]:
        """Return enabled servers."""
        return tuple(server for server in self.servers if server.enabled)


@dataclass(slots=True, frozen=True)
class McpSessionServerPolicy:
    """Session-local MCP server/tool policy."""

    enabled: bool | None = None
    enabled_tools: tuple[str, ...] | None = None
    disabled_tools: tuple[str, ...] | None = None


@dataclass(slots=True)
class McpSessionPolicy:
    """Mutable MCP policy overrides for one interactive session."""

    servers: dict[str, McpSessionServerPolicy]
    injected_servers: tuple[McpServerConfig, ...] = ()

    @classmethod
    def empty(cls) -> McpSessionPolicy:
        """Return an empty session policy."""
        return cls(servers={})


def load_mcp_config(
    *,
    root: Path,
    home: Path,
    session_policy: McpSessionPolicy | None = None,
) -> McpConfig:
    """Load and merge global and workspace MCP config files."""
    resolved_home = home.resolve()
    resolved_root = root.resolve()
    candidates = (
        resolved_home / GLOBAL_MCP_CONFIG_RELATIVE_PATH,
        resolved_root / MCP_CONFIG_RELATIVE_PATH,
    )
    merged: dict[str, McpServerConfig] = {}
    loaded_paths: list[Path] = []
    for path in candidates:
        if not path.is_file():
            continue
        loaded_paths.append(path)
        for server in _load_config_file(path, root=resolved_root):
            merged[server.name] = server
    if session_policy is not None:
        merged.update(
            (server.name, server) for server in session_policy.injected_servers
        )
    servers = tuple(merged[name] for name in sorted(merged))
    if session_policy is not None:
        servers = apply_mcp_session_policy(servers, session_policy)
    return McpConfig(servers=servers, paths=tuple(loaded_paths))


def apply_mcp_session_policy(
    servers: tuple[McpServerConfig, ...],
    policy: McpSessionPolicy,
) -> tuple[McpServerConfig, ...]:
    """Apply session-local MCP overrides to server configs."""
    return tuple(_apply_server_policy(server, policy) for server in servers)


def _apply_server_policy(
    server: McpServerConfig, policy: McpSessionPolicy
) -> McpServerConfig:
    override = policy.servers.get(server.name)
    if override is None:
        return server
    return replace(
        server,
        enabled=server.enabled if override.enabled is None else override.enabled,
        enabled_tools=(
            server.enabled_tools
            if override.enabled_tools is None
            else override.enabled_tools
        ),
        disabled_tools=(
            server.disabled_tools
            if override.disabled_tools is None
            else override.disabled_tools
        ),
    )


def _load_config_file(path: Path, *, root: Path) -> tuple[McpServerConfig, ...]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid MCP config `{path}`: {exc}") from exc
    except OSError as exc:
        raise ValueError(f"Could not read MCP config `{path}`: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"Invalid MCP config `{path}`: expected a JSON object")
    servers = payload.get("mcp_servers")
    if servers is None:
        servers = payload.get("mcpServers")
    if servers is None:
        return ()
    if not isinstance(servers, dict):
        raise ValueError(f"Invalid MCP config `{path}`: mcp_servers must be an object")
    return tuple(
        _parse_server(name, value, source_path=path, root=root)
        for name, value in sorted(servers.items())
    )


def _parse_server(
    name: object, value: object, *, source_path: Path, root: Path
) -> McpServerConfig:
    if not isinstance(name, str) or not name.strip():
        raise ValueError(
            f"Invalid MCP config `{source_path}`: server names must be non-empty"
        )
    if not isinstance(value, dict):
        raise ValueError(
            f"Invalid MCP config `{source_path}`: server `{name}` must be an object"
        )
    try:
        raw = _RawServerEntry.model_validate(value)
    except ValidationError as exc:
        raise ValueError(f"Invalid MCP config `{source_path}`: {exc}") from exc
    return raw.to_config(name=name.strip(), source_path=source_path, root=root)


def _resolve_cwd(raw: str | None, *, source_path: Path, root: Path) -> Path | None:
    if raw is None:
        return None
    path = Path(raw).expanduser()
    if path.is_absolute():
        return path.resolve()
    base = root if raw.startswith(".") else source_path.parent
    return (base / path).resolve()


def server_supports_tool(server: McpServerConfig, tool_name: str) -> bool:
    """Return whether config exposes a tool from a server."""
    if server.enabled_tools is not None and tool_name not in server.enabled_tools:
        return False
    return tool_name not in server.disabled_tools


def compact_tool_schema(schema: object, *, include_schema: bool) -> object | None:
    """Return a compact schema for optional inspection output."""
    if not include_schema or not isinstance(schema, dict):
        return None
    mapping = cast(dict[str, object], schema)
    return {
        key: mapping[key]
        for key in ("type", "properties", "required", "additionalProperties")
        if key in mapping
    }
