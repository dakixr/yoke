"""MCP server manager used by yoke tools and CLI commands."""

from __future__ import annotations

import threading
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from yoke.mcp.client import (
    JSON,
    McpClient,
    McpClientError,
    McpToolInfo,
    create_mcp_client,
)
from yoke.mcp.config import (
    McpConfig,
    McpServerConfig,
    McpSessionPolicy,
    compact_tool_schema,
    load_mcp_config,
    server_supports_tool,
)
from yoke.mcp.results import project_tool_result

_SUPPORTED_CLIENT_TRANSPORTS = frozenset({"stdio", "streamable-http", "http"})


@dataclass(slots=True, frozen=True)
class _ServerInspection:
    name: str
    transport: str
    enabled: bool
    status: str
    tools: tuple[dict[str, object], ...] = ()
    error: str | None = None
    truncated: bool | None = None

    def to_dict(self) -> dict[str, object]:
        entry: dict[str, object] = {
            "name": self.name,
            "transport": self.transport,
            "enabled": self.enabled,
            "status": self.status,
            "tools": list(self.tools),
        }
        if self.error is not None:
            entry["error"] = self.error
        if self.truncated is not None:
            entry["truncated"] = self.truncated
        return entry


def _matches_server(server: McpServerConfig, needle: str | None) -> bool:
    return needle is None or needle in server.name.lower()


def _matches_tool(tool: McpToolInfo, needle: str | None) -> bool:
    return needle is None or (
        needle in tool.name.lower() or needle in tool.description.lower()
    )


def _tool_summary(tool: McpToolInfo, *, include_schema: bool) -> dict[str, object]:
    description = " ".join(tool.description.split())
    if len(description) > 240:
        description = description[:239].rstrip() + "…"
    summary: dict[str, object] = {"name": tool.name, "description": description}
    schema = compact_tool_schema(tool.input_schema, include_schema=include_schema)
    if schema is not None:
        summary["input_schema"] = schema
    return summary


class McpManager:
    """Own MCP clients for configured servers."""

    def __init__(
        self,
        config: McpConfig,
        *,
        root: Path,
        config_loader: Callable[[], McpConfig] | None = None,
        base_environment: Mapping[str, str] | None = None,
    ) -> None:
        self.base_environment = base_environment
        self.config = config
        self.root = root.resolve()
        self._config_loader = config_loader
        self._config_lock = threading.RLock()
        self._clients: dict[str, McpClient] = {}
        self._clients_lock = threading.Lock()
        self._server_locks: dict[str, threading.Lock] = {}
        self._closed = False

    @classmethod
    def from_paths(
        cls,
        *,
        root: Path,
        home: Path,
        session_policy: McpSessionPolicy | None = None,
        base_environment: Mapping[str, str] | None = None,
    ) -> McpManager:
        """Create a manager from global and workspace config files."""

        def load() -> McpConfig:
            return load_mcp_config(
                root=root,
                home=home,
                session_policy=session_policy,
            )

        return cls(
            load(), root=root, config_loader=load, base_environment=base_environment
        )

    @property
    def servers(self) -> tuple[McpServerConfig, ...]:
        """Return enabled servers."""
        with self._config_lock:
            return self.config.enabled_servers

    def has_servers(self) -> bool:
        """Return whether any enabled MCP server is configured."""
        return bool(self.servers)

    def close(self) -> None:
        """Close all active clients."""
        with self._config_lock:
            with self._clients_lock:
                self._closed = True
                server_names = tuple(self._clients)
            self._close_clients(server_names)

    def refresh_config(self) -> str | None:
        """Reload configuration, returning a diagnostic without changing it on failure."""
        with self._config_lock:
            return self._refresh_config_locked()

    def _refresh_config_locked(self) -> str | None:
        if self._config_loader is None:
            return None
        try:
            refreshed = self._config_loader()
        except Exception as exc:  # noqa: BLE001 - config reload reports failures as diagnostics
            return f"MCP config reload failed: {exc}"
        if refreshed == self.config:
            return None
        previous = {server.name: server for server in self.config.servers}
        current = {server.name: server for server in refreshed.servers}
        with self._clients_lock:
            changed = sorted(
                name
                for name in self._clients
                if previous.get(name) != current.get(name)
            )
        close_error: Exception | None = None
        try:
            self._close_clients(changed)
        except Exception as exc:  # noqa: BLE001 - config reload reports close failures as diagnostics
            close_error = exc
        self.config = refreshed
        if close_error is not None:
            return (
                f"MCP config reloaded, but closing an old client failed: {close_error}"
            )
        return None

    def _close_clients(self, server_names: Iterable[str]) -> None:
        """Close every named client, then raise the first close failure."""
        first_error: BaseException | None = None
        for server_name in server_names:
            try:
                self._close_one_client(server_name)
            except BaseException as exc:  # noqa: BLE001 - close every client before re-raising the first failure
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error

    def _close_one_client(self, server_name: str) -> None:
        with self._server_lock(server_name):
            client = self._pop_client(server_name)
            if client is not None:
                client.close()

    def status_text(self, server_name: str | None = None) -> str:
        """Return human-readable MCP status."""
        entries, error = self._inspect_entries(server=server_name)
        if error is not None:
            return error
        if not entries:
            paths = (
                ", ".join(str(path) for path in self.config.paths) or "no config files"
            )
            return f"MCP: no enabled servers ({paths})"
        lines = [f"MCP: {len(entries)} server(s)"]
        for entry in entries:
            lines.extend(_format_status_entry(entry))
        return "\n".join(lines)

    def inspect(
        self,
        *,
        server: str | None = None,
        query: str | None = None,
        include_schemas: bool = False,
    ) -> dict[str, object]:
        """Inspect configured servers and compact tool metadata."""
        entries, error = self._inspect_entries(
            server=server, query=query, include_schemas=include_schemas
        )
        if error is not None:
            payload: dict[str, object] = {"ok": False, "error": error}
            if server is None or error.startswith("MCP config reload"):
                payload["config_paths"] = [str(path) for path in self.config.paths]
            return payload
        return {
            "ok": True,
            "servers": [entry.to_dict() for entry in entries],
            "config_paths": [str(path) for path in self.config.paths],
        }

    def _inspect_entries(
        self,
        *,
        server: str | None = None,
        query: str | None = None,
        include_schemas: bool = False,
    ) -> tuple[list[_ServerInspection], str | None]:
        reload_error = self.refresh_config()
        if reload_error is not None:
            return [], reload_error
        selected = self._selected_servers(server)
        if server is not None and not selected:
            return [], f"Unknown or disabled MCP server: {server}"
        needle = query.lower().strip() if query else None
        return [
            self._inspect_one(config, needle=needle, include_schemas=include_schemas)
            for config in selected
        ], None

    def _inspect_one(
        self,
        config: McpServerConfig,
        *,
        needle: str | None,
        include_schemas: bool,
    ) -> _ServerInspection:
        if config.transport not in _SUPPORTED_CLIENT_TRANSPORTS:
            return _ServerInspection(
                name=config.name,
                transport=config.transport,
                enabled=config.enabled,
                status="unsupported",
                error=f"transport `{config.transport}` is not supported yet",
            )
        server_matches = _matches_server(config, needle)
        try:
            with self._lease_configured_server(config):
                tools = [
                    tool
                    for tool in self._client(config).list_tools()
                    if server_supports_tool(config, tool.name)
                    and (server_matches or _matches_tool(tool, needle))
                ]
        except Exception as exc:  # noqa: BLE001 - one broken server cannot hide the others
            return _ServerInspection(
                name=config.name,
                transport=config.transport,
                enabled=config.enabled,
                status="error",
                error=str(exc),
            )
        return _ServerInspection(
            name=config.name,
            transport=config.transport,
            enabled=config.enabled,
            status="ready",
            tools=tuple(
                _tool_summary(tool, include_schema=include_schemas)
                for tool in tools[:100]
            ),
            truncated=len(tools) > 100,
        )

    def call_tool(
        self,
        *,
        server: str,
        tool: str,
        arguments: JSON,
        cancel_requested: Callable[[], bool] | None = None,
    ) -> dict[str, object]:
        """Call a configured MCP server tool and compact the result."""
        try:
            with self._lease_server(server) as config:
                if config.transport not in _SUPPORTED_CLIENT_TRANSPORTS:
                    return {
                        "ok": False,
                        "error": f"MCP transport `{config.transport}` is not supported yet",
                    }
                if not server_supports_tool(config, tool):
                    return {
                        "ok": False,
                        "error": f"MCP tool is disabled: {server}/{tool}",
                    }
                client = self._client(config)
                if tool not in {item.name for item in client.list_tools()}:
                    return {"ok": False, "error": f"Unknown MCP tool: {server}/{tool}"}
                result = client.call_tool(
                    tool, arguments, cancel_requested=cancel_requested
                )
        except Exception as exc:  # noqa: BLE001 - MCP failures are tool results, not crashes
            return {"ok": False, "error": str(exc)}
        return project_tool_result(result, server=server, tool=tool)

    def list_configured_tools(
        self, server: McpServerConfig, *, force: bool = False
    ) -> tuple[McpToolInfo, ...]:
        """Return all tools advertised by a configured server."""
        with self._lease_server(server.name) as config:
            if config.transport not in _SUPPORTED_CLIENT_TRANSPORTS:
                return ()
            return tuple(self._client(config).list_tools(force=force))

    @contextmanager
    def server_client(
        self, name: str, *, tool: str | None = None
    ) -> Generator[tuple[McpServerConfig, McpClient]]:
        """Lease a configured client through schema validation and dispatch."""
        try:
            with self._lease_server(name) as config:
                if tool is not None and not server_supports_tool(config, tool):
                    raise ValueError(f"MCP tool is disabled: {name}/{tool}")
                yield config, self._client(config)
        except McpClientError as exc:
            raise ValueError(str(exc)) from exc

    @contextmanager
    def _lease_server(self, name: str) -> Generator[McpServerConfig]:
        config, lock, reload_error = self._acquire_server(name)
        if reload_error is not None:
            raise McpClientError(reload_error)
        if config is None or lock is None:
            raise McpClientError(f"Unknown or disabled MCP server: {name}")
        try:
            yield config
        finally:
            lock.release()

    @contextmanager
    def _lease_configured_server(self, config: McpServerConfig) -> Generator[None]:
        current, lock, error = self._acquire_server(config.name)
        if error is not None or current != config or lock is None:
            if lock is not None:
                lock.release()
            raise McpClientError(
                f"MCP server configuration changed during inspection: {config.name}"
            )
        try:
            yield
        finally:
            lock.release()

    def _acquire_server(
        self, name: str
    ) -> tuple[McpServerConfig | None, threading.Lock | None, str | None]:
        while True:
            with self._config_lock:
                reload_error = self._refresh_config_locked()
                if reload_error is not None:
                    return None, None, reload_error
                config = self._server_unlocked(name)
                if config is None:
                    return None, None, None
                lock = self._server_lock(name)
                if lock.acquire(blocking=False):
                    return config, lock, None
            with lock:
                pass

    def _client(self, server: McpServerConfig) -> McpClient:
        with self._clients_lock:
            if self._closed:
                raise McpClientError("MCP manager is closed")
            client = self._clients.get(server.name)
            if client is None:
                client = (
                    create_mcp_client(server, root=self.root)
                    if self.base_environment is None
                    else create_mcp_client(
                        server, root=self.root, base_environment=self.base_environment
                    )
                )
                self._clients[server.name] = client
            return client

    def _server_lock(self, server_name: str) -> threading.Lock:
        with self._clients_lock:
            lock = self._server_locks.get(server_name)
            if lock is None:
                lock = threading.Lock()
                self._server_locks[server_name] = lock
            return lock

    def _pop_client(self, server_name: str) -> McpClient | None:
        with self._clients_lock:
            return self._clients.pop(server_name, None)

    def _server(self, name: str) -> McpServerConfig | None:
        with self._config_lock:
            return self._server_unlocked(name)

    def _server_unlocked(self, name: str) -> McpServerConfig | None:
        return next(
            (server for server in self.config.enabled_servers if server.name == name),
            None,
        )

    def _selected_servers(self, server: str | None) -> tuple[McpServerConfig, ...]:
        if server is None:
            return self.servers
        found = self._server(server)
        return () if found is None else (found,)


def _format_status_entry(entry: _ServerInspection) -> list[str]:
    suffix = f" — {entry.error}" if entry.error else ""
    lines = [f"  {entry.name}: {entry.status}, {len(entry.tools)} tool(s){suffix}"]
    for tool in entry.tools[:25]:
        description = str(tool.get("description") or "").strip()
        detail = f" — {description}" if description else ""
        lines.append(f"    - {tool.get('name')}{detail}")
    if len(entry.tools) > 25:
        lines.append(f"    ... {len(entry.tools) - 25} more")
    return lines
